"""The 5 driving stops: which question comes next, and marking it.

All marking happens here, on the server. The page only ever gets the current question, never an answer
key, and a result sent by the browser is ignored. Progress is DriveProgress: `state` holds where the
student is inside each stop, so they can close the page and carry on.

The lessons (driving_lessons.json, one set per grade 5-12) come from the approved prototype.
"""

from __future__ import annotations

import json
import math
import random
from functools import lru_cache
from pathlib import Path

VIEW, SORT, HAZARD, SCAM, TEST = 1, 2, 3, 4, 5
STOPS = {
    VIEW: {"title": "Your view", "minutes": 3, "hook": "Every good driver knows the rules of the road."},
    SORT: {"title": "Traffic light", "minutes": 4, "hook": "Red, amber or green? Check before you type."},
    HAZARD: {"title": "Spot the hazard", "minutes": 3, "hook": "AI can sound sure and still be wrong."},
    SCAM: {"title": "Scams and deepfakes", "minutes": 4, "hook": "Not every voice on the road is real."},
    TEST: {"title": "Road test", "minutes": 3, "hook": "Six questions stand between you and your licence."},
}
TOPIC_STOP = {"vote": VIEW, "sort": SORT, "hazard": HAZARD, "scam": SCAM}
SCENES = (("fog", "Fog: made-up facts"), ("rain", "Rain: a privacy slip"), ("night", "Night: bias"))
FLAGS, ACT = 100, 101  # the last two checkpoints of stop 4
TEST_QUESTIONS, TEST_PASS = 6, 5
SCAM_PASS, HAZARD_PASS = 4, 2
MAX_FLAG_MISSES = 3


class BadAnswer(Exception):
    """The request doesn't fit the question the student is on."""


@lru_cache(maxsize=1)
def _lessons() -> dict:
    return json.loads(Path(__file__).with_name("driving_lessons.json").read_text(encoding="utf-8"))


def lesson(grade: int) -> dict:
    return _lessons()[str(grade)]


def _choice(value, size: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < size:
        raise BadAnswer
    return value


# --- the question the student is on ---

def question(progress, stop: int, les: dict) -> dict:
    st = _state(progress, stop, les)
    if stop == VIEW:
        return {"kind": "vote", "items": [{"text": v[0], "practice": v[1]} for v in les["vote"]]}
    if stop == SORT:
        size = len(les["sort"])
        back = st["n"] >= size
        return {"kind": "sort", "text": les["sort"][st["q"][st["n"]]][0], "back": back,
                "n": st["n"] + 1, "of": size, "left": len(st["q"]) - st["n"]}
    if stop == HAZARD:
        key, name = SCENES[st["r"]]
        h = les["hazard"][key]
        return {"kind": "hazard", "scene": name, "text": h["q"], "ai_answer": h.get("ctx", ""), "options": h["o"],
                "closed": st["closed"], "n": st["r"] + 1, "of": len(SCENES)}
    if stop == SCAM:
        k, size = st["q"][st["n"]], len(les["real"]) + 2
        base = {"back": st["n"] >= size, "n": st["n"] + 1, "of": size, "left": len(st["q"]) - st["n"]}
        if k == FLAGS:
            return {**base, "kind": "flags", "text": les["flags"]["who"], "parts": [f[0] for f in les["flags"]["f"]],
                    "found": st["hits"]}
        if k == ACT:
            return {**base, "kind": "act", "text": les["act"]["q"], "options": les["act"]["o"]}
        sender, sub, label, text = les["real"][k][:4]
        return {**base, "kind": "real", "sender": sender, "sub": sub, "label": label, "text": text}
    q = les["test"][st["q"][st["n"]]]
    answers = [q[1], *q[2]]
    return {"kind": "test", "text": q[0], "options": [answers[i] for i in st["o"][st["n"]]],
            "n": st["n"] + 1, "of": TEST_QUESTIONS, "right": st["c"]}


# --- marking ---

def answer(progress, stop: int, les: dict, data: dict) -> dict:
    """Marks one answer and moves the student on. Returns the feedback; "result" is there once the stop
    is over. Changes `progress` but doesn't save it."""
    st = _state(progress, stop, les)
    out = {VIEW: _vote, SORT: _sort, HAZARD: _hazard, SCAM: _scam, TEST: _test}[stop](progress, st, les, data)
    if "result" in out:
        progress.state.pop(str(stop), None)
        if out["result"]["passed"]:
            progress.stops_done = sorted({*progress.stops_done, stop})
            if progress.need == stop:
                progress.need = 0
    return out


def _state(progress, stop: int, les: dict) -> dict:
    key = str(stop)
    if key not in progress.state:
        progress.state[key] = {
            VIEW: lambda: {},
            SORT: lambda: {"q": list(range(len(les["sort"]))), "n": 0, "ok": 0},
            HAZARD: lambda: {"r": 0, "f": 0, "closed": []},
            SCAM: lambda: {"q": [*range(len(les["real"])), FLAGS, ACT], "n": 0, "res": {}, "hits": [], "miss": 0},
            TEST: lambda: _draw(progress, les),
        }[stop]()
    return progress.state[key]


def _draw(progress, les: dict) -> dict:
    """Six questions, ones not seen before first, with their answers in a new order."""
    seen = progress.state.get("seen", [])
    fresh = [i for i in range(len(les["test"])) if i not in seen]
    old = [i for i in range(len(les["test"])) if i in seen]
    if len(fresh) < TEST_QUESTIONS:
        progress.state["seen"] = []
    random.shuffle(fresh)
    random.shuffle(old)
    picked = (fresh + old)[:TEST_QUESTIONS]
    return {"q": picked, "o": [random.sample(range(1 + len(les["test"][i][2])), 1 + len(les["test"][i][2]))
                               for i in picked], "n": 0, "c": 0, "bad": []}


def _result(ok: int, of: int, need: int) -> dict:
    return {"passed": ok >= need, "ok": ok, "of": of, "need": need}


def _vote(progress, st, les, data) -> dict:
    """All votes come in one go at the end, so nothing is kept about who is still thinking."""
    votes = data.get("votes")
    if not isinstance(votes, list) or len(votes) != len(les["vote"]):
        raise BadAnswer
    count = [_choice(v, 3) for v in votes]
    return {"votes": count, "result": {"passed": True, "ok": len(count), "of": len(count), "need": 0}}


def _sort(progress, st, les, data) -> dict:
    if data.get("light") not in ("r", "a", "g"):
        raise BadAnswer
    size, k = len(les["sort"]), st["q"][st["n"]]
    _text, light, why = les["sort"][k]
    ok = data["light"] == light
    if not ok:
        st["q"].append(k)  # comes back until they know it
    elif st["n"] < size:
        st["ok"] += 1
    st["n"] += 1
    out = {"ok": ok, "light": light, "why": why}
    if st["n"] >= len(st["q"]):
        out["result"] = _result(st["ok"], size, math.ceil(size * .6))
    return out


def _hazard(progress, st, les, data) -> dict:
    h = les["hazard"][SCENES[st["r"]][0]]
    k = _choice(data.get("choice"), len(h["o"]))
    if k in st["closed"]:
        raise BadAnswer
    if k != h["a"]:
        st["closed"].append(k)
        return {"ok": False, "why": h["why"][k], "stay": True}
    st["f"] += not st["closed"]
    st["r"], st["closed"] = st["r"] + 1, []
    out = {"ok": True, "why": h["ok"]}
    if st["r"] >= len(SCENES):
        out["result"] = _result(st["f"], len(SCENES), HAZARD_PASS)
    return out


def _scam(progress, st, les, data) -> dict:
    k = st["q"][st["n"]]
    if k == FLAGS:
        parts = les["flags"]["f"]
        i = _choice(data.get("part"), len(parts))
        kind = parts[i][1]
        if i in st["hits"]:
            raise BadAnswer
        if kind == 1:
            st["hits"].append(i)
        elif kind == 0:
            st["miss"] += 1
        total = sum(1 for p in parts if p[1] == 1)
        out = {"flag": ("ordinary", "strong", "weak")[kind], "found": st["hits"], "stay": True}
        if len(st["hits"]) < total:
            return out
        ok = st["miss"] < MAX_FLAG_MISSES
        out = {"flag": "strong", "found": list(st["hits"]), "ok": ok, "why": les["flags"]["ok"]}
        st["hits"], st["miss"] = [], 0
    elif k == ACT:
        ok = _choice(data.get("choice"), len(les["act"]["o"])) == les["act"]["a"]
        out = {"ok": ok, "right": les["act"]["a"], "why": les["act"]["ok"]}
    else:
        if data.get("pick") not in ("real", "fake"):
            raise BadAnswer
        truth, clues, why = les["real"][k][4:7]
        ok = data["pick"] == truth
        out = {"ok": ok, "truth": truth, "clues": clues, "why": why}
    st["res"].setdefault(str(k), int(ok))  # only the first try counts
    if not ok:
        st["q"].append(k)
    st["n"] += 1
    if st["n"] >= len(st["q"]):
        out["result"] = _result(sum(st["res"].values()), len(les["real"]) + 2, SCAM_PASS)
    return out


def _test(progress, st, les, data) -> dict:
    k, order = st["q"][st["n"]], st["o"][st["n"]]
    q = les["test"][k]
    ok = order[_choice(data.get("choice"), len(order))] == 0
    if ok:
        st["c"] += 1
    else:
        st["bad"].append(k)
        progress.topics_missed[q[4]] = progress.topics_missed.get(q[4], 0) + 1
    st["n"] += 1
    # A wrong answer is explained after the test, not in the middle of it.
    out = {"ok": ok, "why": q[3] if ok else "You can read about this one after the test."}
    if st["n"] < TEST_QUESTIONS:
        return out
    progress.tries += 1
    progress.score = max(progress.score or 0, st["c"])
    progress.state["seen"] = [*progress.state.get("seen", []), *st["q"]]
    result = _result(st["c"], TEST_QUESTIONS, TEST_PASS)
    if not result["passed"]:
        missed = [les["test"][i] for i in st["bad"]]
        result["review"] = [{"text": m[0], "right": m[1], "why": m[3], "stop": TOPIC_STOP[m[4]]} for m in missed]
        progress.state["fails"] = progress.state.get("fails", 0) + 1
        if progress.state["fails"] >= 2:  # drive the stop they missed most before the next test
            stops = [TOPIC_STOP[m[4]] for m in missed]
            progress.need = max(sorted(set(stops)), key=stops.count)
            progress.state["fails"] = 0
        result["again"] = progress.need
    out["result"] = result
    return out
