"""The admin's AI policy, in the Gmail side panel. Same rules and the same api/ modules as the
Slack, Teams and Classroom Admin Centers; only the cards are ours.

    section(user, org)         "Your AI policy" in the Admin Center: the 14 topics, which ones the
                               team agrees to, and the uploaded policy's progress
    topic_card(org, n, a)      one topic: its questions (AIDL's recommended answers already picked),
                               a preview of the card, "Add to our policy"
    upload_offer(event, ...)   on an email with a policy file attached: "Use this file"

The admin chooses which topics go in (Trial: 2 topics, paid plans: all of them; the same two as Slack, Teams and
Classroom, api.policy_cards.free_topics). A company has 14 topics, a hospital its own 15, a school 16. Paid plans can also
use their own policy file: Gmail cards can't pick a file, so the admin opens the email that has it
attached and AIDL reads it from there (google_api.attachment) and turns it into the 14 cards
(api/aup_upload.py, the same as the other platforms).
"""

from __future__ import annotations

from django.http import QueryDict

from api import aup_builder, aup_store, aup_upload, editions
from api import policy_cards as pc
from api.models import AIDLUser, AupUpload, Organization

from . import addon as ui
from . import addon_cards, addon_school, google_api, progress

MAX_UPLOAD_BYTES = 10 * 1024 * 1024


# ---------- the Admin Center section ----------

GREEN, AMBER = ui.GREEN, ui.AMBER

is_locked, ordered = pc.is_locked, pc.ordered  # which topics the plan includes, and their order: the same everywhere


def _topic(org: Organization, n: int, status: str, color: str, button: dict) -> dict:
    """One topic: its name, a coloured status line under it, and Add / Edit."""
    return ui._item(f"{pc.icon(org, n)} {ui._esc(pc.short(org, n))}", status, color, button)


def section(user: AIDLUser, org: Organization) -> list:
    states = pc.statuses(org)
    agreed = {a["n"]: a["agreed"] for a in progress.agreed(org)}
    open_topics = [n for n in ordered(org) if not is_locked(org, n)]
    locked = [n for n in ordered(org) if is_locked(org, n)]
    chosen = [n for n in open_topics if n in states]
    rows = [
        ui._text(f"{ui._bar(len(chosen), len(open_topics))}<br><b>{len(chosen)} of {len(open_topics)}</b> "
                 "policy cards approved"),
        ui._muted("Every card is ready, written with AIDL's recommended rules. Approve it as it is, or change a "
                  "rule first. Your team agrees to each approved card in Gmail."),
    ]
    if len(open_topics) - len(chosen) > 1:
        rows.append(ui._buttons(ui._button(f"✅ Approve all {len(open_topics) - len(chosen)} recommended cards",
                                           "policy_approve_all", filled=True)))
    rows += _upload_rows(org)
    for n in open_topics:
        st = states.get(n)
        rows.append(ui._divider())
        if st is None:
            rows.append(_topic(org, n, "○ Not approved yet", AMBER, ui._button("Open", "policy_open", n=n)))
        elif st["state"] == "scheduled":
            rows.append(_topic(org, n, f"✅ Approved · from {st['send_on']}", GREEN,
                               ui._button("Edit", "policy_open", n=n)))
        else:
            rows.append(_topic(org, n, f"✅ Approved · {agreed.get(n, 0)} agreed", GREEN,
                               ui._button("Edit", "policy_open", n=n)))
    if locked:
        names = " · ".join(f"{pc.icon(org, n)} {ui._esc(pc.short(org, n))}" for n in locked)
        rows += [
            ui._divider(),
            ui._text(f"🔒 <b>Unlock with a paid plan</b> · {len(locked)} more topics"),
            ui._muted("Upgrade to give your team the full AI policy."),
            ui._muted(names),
            ui._muted("Paid plans also turn your own policy file into cards."),
            ui._buttons(ui._button("⭐ See plans", "open", v="plan")),
        ]
    if aup_upload.can_upload(org) and not _has_policy_file(org):
        rows += [ui._divider(),
                 ui._text("📎 <b>Have your own AI policy?</b>"),
                 ui._muted("Open the email that has it attached (PDF or Word), then click the AIDL icon: "
                           "AIDL turns it into your policy cards.")]
    return rows


def _has_policy_file(org: Organization) -> bool:
    """A policy file was uploaded (being read, ready or in use), so "Have your own AI policy?" isn't
    offered again. A file that couldn't be read doesn't count: the admin can try another one."""
    up = aup_upload.latest(org)
    return up is not None and up.status != AupUpload.Status.FAILED


def _upload_rows(org: Organization) -> list:
    """The latest uploaded policy file, while it's being read or waiting for the admin's OK."""
    up = aup_upload.latest(org) if aup_upload.can_upload(org) else None
    if up is None or up.status == AupUpload.Status.PUBLISHED:
        return []
    name = ui._esc(up.file_name)
    if up.status == AupUpload.Status.PROCESSING:
        return [ui._text(f"⏳ <b>Reading {name}</b>. AIDL is turning it into your policy cards (about a minute)."),
                ui._buttons(_check_button(up))]
    if up.status == AupUpload.Status.FAILED:
        return [ui._text(f"⚠️ <b>{name}</b> couldn't be turned into cards: {ui._esc(up.error)}")]
    return _ready_rows(up)


def _ready_rows(up: AupUpload) -> list:
    """A file whose cards are ready: what came from it, and "Use these cards"."""
    file_name = ui._esc(up.file_name)
    cards = aup_upload.cards_of(up)
    name = aup_upload.cards_set(cards)
    warn = aup_upload.warnings(cards)
    rows = [ui._text(f"📎 <b>Your policy file is ready: {file_name}</b><br>{len(cards) - len(warn['not_covered'])} of "
                     f"{len(cards)} topics come from your file"
                     + (f"; {len(warn['not_covered'])} aren't in it, so those cards say to ask your AIDL admin"
                        if warn["not_covered"] else "") + ".")]
    for c in sorted(cards, key=lambda c: c["no"]):
        rows.append(ui._row(f"{pc.icon_in(name, c['no'])} <b>{ui._esc(c['title'])}</b>",
                            ui._esc(c["headline"]) if c["covered"] else "Not in your file"))
    rows.append(ui._buttons(ui._button("✅ Use these cards as our policy", "policy_publish", upload=up.pk,
                                       filled=True)))
    rows.append(ui._text('<font color="#5E5843">They replace the topics above, for everyone.</font>'))
    return rows


# ---------- one topic ----------

REPORT_EMAIL = "n12.2.a"  # "How do people reach them?" → Email: the address the AI policy questions need


def answers(org: Organization, user: AIDLUser | None = None) -> dict:
    """What the admin chose so far. The report address starts as this admin's own email, so the card isn't
    added without one."""
    a = aup_store.answers(org, with_tools=False)
    if user is not None and user.email and aup_builder.set_of(a["answers"]) == aup_builder.AI:
        a["fills"].setdefault(REPORT_EMAIL, user.email)
    return a


def _says(q: dict, a: dict) -> list:
    """Under a question: "Check this" (a riskier choice) and the sentence this answer writes."""
    warn = aup_builder.warning(q, a["answers"])
    text = aup_builder.clause(q, a["answers"], a["fills"])
    if not text and aup_builder.set_of(a["answers"]) == aup_builder.CLASSIC:
        return []  # some classic answers write no sentence on purpose
    empty = "Answer this to write the sentence." if q["required"] else "Nothing. You can leave this empty."
    return ([ui._muted(f"⚠️ <b>Check this:</b> {ui._esc(warn)}")] if warn else []) + [
        ui._muted(f"📝 <b>Your policy will say:</b> {ui._esc(text or empty)}")]


def _selection(name: str, label: str, kind: str, items: list[tuple[str, str, bool]]) -> dict:
    return {"selectionInput": {"name": name, "label": label, "type": kind,
                               "items": [{"text": t, "value": v, "selected": s} for t, v, s in items]}}


def _text_input(name: str, label: str, value: str = "", hint: str = "") -> dict:
    field = {"name": name, "label": label, "value": value or ""}
    if hint:
        field["hintText"] = hint
    return {"textInput": field}


def _limits(org: Organization, a: dict) -> list[dict]:
    """What may go into each approved tool, where the policy sets that tool by tool ("Including patient data")."""
    if not aup_builder.limits_apply(a["answers"]):
        return []
    chosen = a["answers"].get(aup_builder.tools_id(aup_store.policy_set(org))) or {}
    note = ui._muted("Tick your tools and press Update preview, then choose what data may go into each one. "
                     "A new tool starts on public data only.")
    return [note] + [
        _selection(f"limit|{t}", f"Data allowed in {t}", "DROPDOWN",
                   [(label, key, chosen.get(t, "pub") == key)
                    for key, label in aup_builder.bank(aup_store.policy_set(org))["limits"]]) for t in a["tools"]]


AGES = (("staff", "Staff only"), *((str(n), f"Students from age {n}") for n in (10, 13, 16, 18)))


def _ages(org: Organization, a: dict) -> list[dict]:
    """A school: may students use each approved tool, and from what age."""
    if not editions.is_school(org) or not a["tools"]:
        return []
    chosen = a["answers"].get(aup_builder.AGES) or {}
    return [_selection(f"age|{t}", f"Who can use {t}", "DROPDOWN",
                       [(label, key, chosen.get(t, "staff") == key) for key, label in AGES]) for t in a["tools"]]


def topic_card(org: Organization, n: int, a: dict, notice: str = "") -> dict:
    """The topic's questions as Gmail inputs (the same field names as the Teams / Classroom forms, so
    api.teams_portal._read_policy reads them), the card's words, and the buttons."""
    from api.teams_portal import _needs_fill

    widgets = []
    for q in pc.questions(n, a["answers"]):
        value = a["answers"].get(q["id"])
        chosen = value if isinstance(value, list) else [value]
        label = q["text"] + (" (pick any)" if q["type"] == "multi" else "")
        if q["type"] == "lead":
            widgets += [ui._text(f"<b>{ui._esc(q['text'])}</b>"), *addon_school.lead_inputs(value or {}), *_says(q, a)]
            continue
        if q["type"] == "text":
            widgets.append(_text_input(f"q|{q['id']}", q["text"], value or "", q.get("example") or ""))
            continue
        widgets.append(_selection(f"q|{q['id']}", label, "CHECK_BOX" if q["type"] == "multi" else "RADIO_BUTTON",
                                  [(o["text"] + (" ★" if o.get("recommended") else ""), o["id"], o["id"] in chosen)
                                   for o in q["options"]]))
        for o in q["options"]:
            if o["id"] in chosen and _needs_fill(o):
                own = "Type your own" if o["id"].endswith(".x") else o["text"].replace(" (specify)", "")
                widgets.append(_text_input(f"f|{o['id']}", f"{own}: {q.get('fill_label') or 'details'}",
                                           a["fills"].get(o["id"], "")))
        widgets += _says(q, a)
        if pc.shows_tools(q, a["answers"]):
            offered = aup_builder.bank(aup_store.policy_set(org)).get("tools") or pc.POPULAR_AI_TOOLS
            tools = aup_store.allowed_tools(org, list(dict.fromkeys([*offered, *a["tools"]])))
            widgets.append(_selection("tools", "Approved AI tools", "CHECK_BOX",
                                      [(t, t, t in a["tools"]) for t in tools]))
            widgets.append(_text_input("paste", "Other approved tools", "", "Comma separated"))
            widgets += _limits(org, a) + _ages(org, a)
    widgets += [ui._text(f"⚠️ {ui._esc(w)}") for w in pc.warnings(n, a)] if editions.is_school(org) else []
    preview = pc.lines(n, a)
    existing = aup_store.card(org, n)
    done = ui._button("💾 Save changes" if existing else "✅ Approve this card", "policy_approve", n=n,
                      filled=True, tools_shown=1)
    sections = [
        ui._section(widgets + [ui._buttons(ui._button("↻ Update preview", "policy_preview", n=n, tools_shown=1))],
                    "Your answers (★ = AIDL recommends)"),
        ui._section(addon_cards.rules(preview) or [ui._text("Pick your answers above.")],
                    "What your team will read"),
        ui._section([ui._buttons(done, ui._button("← Back", "open", v="policy", back=1))]),
    ]
    status = "Approved" if existing else "Not approved yet"
    return ui._card(f"{pc.icon(org, n)} {pc.short(org, n)}", status, sections, notice)


def read_form(org: Organization, n: int, form: dict, params: dict) -> dict:
    """The topic card's inputs as {answers, fills, tools} (via the shared form reader)."""
    from api.teams_portal import _read_policy

    post = QueryDict(mutable=True)
    for name, values in form.items():
        post.setlist(name, values)
    for name in ("tools_shown",):
        if params.get(name):
            post[name] = params[name]
    post["n"] = str(n)
    lead = aup_store.answers(org, with_tools=False)["answers"].get(aup_builder.LEAD)
    a, _when, _day = _read_policy(org, post)
    if editions.is_school(org):
        a["answers"][aup_builder.LEAD] = addon_school.read_lead(form) if n == addon_school.LEAD_POINT else lead or {}
    name = aup_store.policy_set(org)
    tid = aup_builder.tools_id(name)
    if tid:  # each tool keeps its data limit
        known, old = dict(aup_builder.bank(name)["limits"]), a["answers"].get(tid) or {}
        typed = {t: (form.get(f"limit|{t}") or [""])[0] for t in a["tools"]}
        a["answers"] = {**a["answers"], tid: {t: typed[t] if typed[t] in known else old.get(t, "pub") for t in a["tools"]}}
    if editions.is_school(org):
        old, ages = a["answers"].get(aup_builder.AGES) or {}, {k for k, _label in AGES[1:]}
        said = {t: (form.get(f"age|{t}") or [old.get(t, "staff")])[0] for t in a["tools"]}
        a["answers"][aup_builder.AGES] = {t: age for t, age in said.items() if age in ages}
    return a


def approve(user: AIDLUser, org: Organization, n: int, a: dict) -> str:
    """"" = approved, else what's missing. Learners see the card the next time they open AIDL (no Slack/Teams
    delivery: deliver=False)."""
    problems = pc.problems(n, a)
    if problems:
        return " ".join(problems.values())
    pc.approve(org, user, n, a, deliver=False)
    return ""


def approve_all(user: AIDLUser, org: Organization) -> str:
    """"Approve all recommended cards": every open topic not approved yet, as it is written now. One that still
    needs something from the admin (e.g. the approved AI tools) is left out and named."""
    done, left = 0, []
    for n in ordered(org):
        if is_locked(org, n) or aup_store.card(org, n):
            continue
        if approve(user, org, n, answers(org, user)):
            left.append(pc.short(org, n))
        else:
            done += 1
    notice = f"✅ Approved {done} policy card{'' if done == 1 else 's'}." if done else "Nothing was approved."
    return notice + (f" Open {'this one' if len(left) == 1 else 'these'} to finish: {', '.join(left)}." if left else "")


# ---------- your own policy file ----------

MESSAGE_SCOPE = "https://www.googleapis.com/auth/gmail.addons.current.message.readonly"


def missing_message_scope(event: dict | None) -> bool:
    """Google's granular consent: the person may have unticked "read the open email" when allowing AIDL.
    Only when Google says which scopes were granted (authorizationEventObject.authorizedScopes)."""
    granted = ((event or {}).get("authorizationEventObject") or {}).get("authorizedScopes")
    return isinstance(granted, list) and bool(granted) and MESSAGE_SCOPE not in granted


def upload_offer(event: dict, user: AIDLUser, org: Organization) -> list:
    """On an email with a policy file attached (admins on a paid plan): "Use this file"."""
    if user.role != AIDLUser.Role.ADMIN or not aup_upload.can_upload(org):
        return []
    if missing_message_scope(event):
        # We can't see the attachments, so offer to ask Google for the permission (a button, not on every
        # email: opening an email shouldn't pop up a permission screen).
        return [ui._section([
            ui._muted("To use a policy file attached to an email, allow AIDL to read the email you have open."),
            ui._buttons(ui._button("Allow AIDL to read this email", "allow_message")),
        ], "Your own AI policy")]
    if aup_upload.busy(org):
        return []  # already reading a file: the policy section shows its progress, no second "Use this file"
    try:
        files = google_api.attachments(event)
    except google_api.GoogleApiError:
        return []
    # A file already turned into cards (waiting for the admin's OK, or in use) isn't offered again; a failed one is.
    up = aup_upload.latest(org)
    if up is not None and up.status in (AupUpload.Status.READY, AupUpload.Status.PUBLISHED):
        files = [f for f in files if f["name"] != up.file_name]
    return [ui._section([
        ui._text(f"📎 <b>{ui._esc(f['name'])}</b> is attached to this email. Use it as {ui._esc(org.name)}'s "
                 "AI policy? AIDL turns it into your policy cards, then you check them before anyone sees them."),
        ui._buttons(ui._button("Use this file as our AI policy", "policy_upload", att=f["id"], name=f["name"],
                               filled=True)),
    ], "Your own AI policy") for f in files[:3]]


def upload(event: dict, user: AIDLUser, org: Organization, attachment_id: str, name: str) -> str:
    if user.role != AIDLUser.Role.ADMIN:
        return "Only your AIDL admins can change the AI policy."
    try:
        data = google_api.attachment(event, attachment_id)
    except google_api.GoogleApiError as exc:
        return "Couldn't open that attachment." if str(exc) == "refused" else str(exc)
    if len(data) > MAX_UPLOAD_BYTES:
        return "That file is too big (10 MB at most)."
    try:
        aup_upload.start(org, user, name, data)
    except aup_upload.UploadError as exc:
        return str(exc.message if hasattr(exc, "message") else exc)
    return ""


# Gmail cards can't refresh themselves, so after "Use this file" (and on "Check now") the panel waits here,
# showing Gmail's own spinner, until the cards are written or WAIT_SECONDS pass (Gmail gives up on a reply
# after about 30 seconds).
WAIT_SECONDS = 20


def wait(org: Organization, seconds: float = WAIT_SECONDS) -> AupUpload | None:
    """The latest upload, once it's no longer being read (or when time runs out)."""
    import time

    end = time.monotonic() + seconds
    while True:
        up = aup_upload.latest(org)
        if up is None or up.status != AupUpload.Status.PROCESSING or time.monotonic() >= end:
            return up
        time.sleep(1.5)


def _check_button(up: AupUpload) -> dict:
    return ui._button("↻ Check now", "policy_check", upload=up.pk, filled=True)


def reading_card(up: AupUpload, still: bool = False) -> dict:
    """While the file is being read: what's happening, with "Check now" right at the top."""
    name = ui._esc(up.file_name)
    lines = [ui._text(f"⏳ <b>AIDL is reading {name}</b> and writing your 14 policy cards."),
             ui._muted("This usually takes about a minute. Press <b>Check now</b> and AIDL shows your cards as "
                       "soon as they're ready." if not still else
                       "Still writing your cards. Press <b>Check now</b> again in a few seconds."),
             ui._buttons(_check_button(up), ui._button("← Back", "home"))]
    return ui._card("📄 Reading your policy", up.file_name, [ui._section(lines)])


def ready_card(up: AupUpload) -> dict:
    """The file's cards are ready: check them, then "Use these cards"."""
    return ui._card("📄 Your policy cards are ready", up.file_name,
                    [ui._section(_ready_rows(up) + [ui._buttons(ui._button("← Back", "home"))])])


def publish(user: AIDLUser, org: Organization, upload_id: str) -> str:
    if user.role != AIDLUser.Role.ADMIN:
        return "Only your AIDL admins can change the AI policy."
    up = AupUpload.objects.filter(pk=upload_id, organization_id=str(org.pk)).first()
    if up is None:
        return "That file isn't there any more. Please use it again."
    try:
        aup_upload.publish(org, up, user)
    except aup_upload.UploadError as exc:
        return str(exc.message if hasattr(exc, "message") else exc)
    return f"✅ Your policy cards now come from {up.file_name}."
