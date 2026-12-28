"""What a Slack customer sees, company and hospital: every popup, Home tab, channel message and employee card is checked
against Slack's own limits (check_view / check_message), and the buttons go through the signed endpoint, so who pressed
and which organization they are in come from Slack and never from the message."""

import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlencode

from django.test import TestCase, override_settings
from django.utils import timezone

from . import (admin_home, admin_setup, aup_builder, aup_store, card_ack, card_approval, card_review_slack, editions,
               employee_flow, licensing, problem_reports, programme, quick_checks, slack_blocks, slack_modals,
               slack_programme, slack_team, traffic_lights)
from . import policy_cards as pc, policy_cards_slack as pcs
from .auth_jwt import create_access_token
from .models import AIDLUser, Organization, ProblemReport
from .slack_cards import build_admin_cards_context
from .slack_client import encrypt_token
from .tests import SlackOnboardingTests, make_org, make_user

LEARNER, ADMIN = AIDLUser.Role.LEARNER, AIDLUser.Role.ADMIN
PLANS = ("trial", "basic", "enterprise")
SECTORS = ("company", "hospital")


# ---------- the block checker (limits from Slack's Block Kit reference) ----------

_LIMITS = {"option": 75, "button": 75, "header": 150, "placeholder": 150}
_BLOCKS = {"section", "divider", "image", "actions", "context", "header", "input"}


def _text(t: dict, limit: int, where: str) -> None:
    assert t.get("type") in ("plain_text", "mrkdwn"), where
    assert 0 < len(t["text"]) <= limit, f"{where}: {len(t['text'])} characters: {t['text'][:80]!r}"


def _option(o: dict, where: str, kind: str) -> None:
    _text(o["text"], _LIMITS["option"], f"{where} option")
    assert 0 < len(o["value"]) <= 150, f"{where} option value {o['value']!r}"
    if "description" in o:
        _text(o["description"], 75, f"{where} description")
    if kind not in ("checkboxes", "radio_buttons"):
        assert o["text"]["type"] == "plain_text", where


def _element(e: dict, where: str) -> None:
    kind = e["type"]
    where = f"{where} {e.get('action_id') or kind}"
    if kind in ("mrkdwn", "plain_text"):  # in a context block
        return _text(e, 3000, where)
    if kind == "image":
        assert len(e["image_url"]) <= 3000 and e["alt_text"], where
        return None
    assert 0 < len(e.get("action_id", "")) <= 255, where
    if kind == "button":
        _text(e["text"], _LIMITS["button"], where)
        assert e["text"]["type"] == "plain_text", where
        assert len(e.get("value", "")) <= 2000 and len(e.get("url", "")) <= 3000, where
        assert e.get("style") in (None, "primary", "danger"), where
        assert e.get("url") is None or e["url"].startswith("http"), where
    if "confirm" in e:
        for key, limit in (("title", 100), ("text", 300), ("confirm", 30), ("deny", 30)):
            _text(e["confirm"][key], limit, f"{where} confirm {key}")
    if "placeholder" in e:
        _text(e["placeholder"], _LIMITS["placeholder"], where)
    options = list(e.get("options") or [])
    for g in e.get("option_groups") or []:
        _text(g["label"], 75, where)
        assert 0 < len(g["options"]) <= 100, where
        options += g["options"]
    if kind in ("static_select", "multi_static_select", "checkboxes", "radio_buttons", "overflow"):
        most = {"checkboxes": 10, "radio_buttons": 10, "overflow": 5}.get(kind, 100 * max(1, len(e.get("option_groups") or [])))
        assert 0 < len(options) <= most, f"{where}: {len(options)} options"
        for o in options:
            _option(o, where, kind)
        values = [o["value"] for o in options]
        assert len(values) == len(set(values)), f"{where}: the same value twice"
        first = e.get("initial_options") or ([e["initial_option"]] if "initial_option" in e else [])
        assert "initial_options" not in e or first, f"{where}: empty initial_options"
        for o in first:
            assert o in options, f"{where}: {o} is not one of the options"
    if kind == "plain_text_input":
        assert len(e.get("initial_value") or "") <= 3000, where


def check_blocks(blocks: list, most: int, *, inputs: bool) -> None:
    assert 0 < len(blocks) <= most, f"{len(blocks)} blocks"
    ids = [b["block_id"] for b in blocks if b.get("block_id")]
    assert len(ids) == len(set(ids)), f"block_id used twice: {sorted(ids)}"
    for i, b in enumerate(blocks):
        kind, where = b["type"], f"block {i} ({b.get('block_id') or b['type']})"
        assert kind in _BLOCKS, where
        assert len(b.get("block_id", "")) <= 255, where
        elements = list(b.get("elements") or []) + [b[k] for k in ("accessory", "element") if k in b]
        if kind == "section":
            assert "text" in b or b.get("fields"), where
            if "text" in b:
                _text(b["text"], 3000, where)
            assert len(b.get("fields") or []) <= 10, where
            for f in b.get("fields") or []:
                _text(f, 2000, where)
        elif kind == "header":
            _text(b["text"], _LIMITS["header"], where)
        elif kind == "image":
            assert b["image_url"].startswith("http") and len(b["image_url"]) <= 3000 and 0 < len(b["alt_text"]) <= 2000, where
        elif kind in ("actions", "context"):
            assert 0 < len(b["elements"]) <= (25 if kind == "actions" else 10), where
        elif kind == "input":
            assert inputs, f"{where}: no inputs here"
            _text(b["label"], 2000, where)
            if "hint" in b:
                _text(b["hint"], 2000, where)
        for e in elements:
            assert e, where
            _element(e, where)
        actions = [e["action_id"] for e in elements if e.get("action_id")]
        assert len(actions) == len(set(actions)), f"{where}: action_id used twice {actions}"


def check_view(view: dict) -> None:
    assert view["type"] == "modal"
    for key in ("title", "submit", "close"):
        if key in view:
            _text(view[key], 24, key)
    assert len(view.get("callback_id", "")) <= 255
    assert len(view.get("private_metadata", "")) <= 3000
    check_blocks(view["blocks"], 100, inputs=True)
    assert "submit" in view or not any(b["type"] == "input" for b in view["blocks"]), "inputs need a submit button"
    assert len(json.dumps(view)) < 250_000


def check_message(message: dict) -> None:
    """A message: its own blocks and its coloured attachments."""
    parts = [message.get("blocks") or [], *(a["blocks"] for a in message.get("attachments") or [])]
    assert sum(map(len, parts)) <= 50 and len(message["text"]) <= 3000, "too long for one message"
    assert any(parts), "an empty message"
    for blocks in filter(None, parts):
        check_blocks(blocks, 50, inputs=False)


class CheckerTests(TestCase):
    def test_it_finds_what_slack_refuses(self):
        ok = {"type": "section", "text": {"type": "mrkdwn", "text": "Hello"}}
        view = {"type": "modal", "title": {"type": "plain_text", "text": "AIDL"}, "blocks": [ok]}
        check_view(view)
        button = {"type": "button", "text": {"type": "plain_text", "text": "Go"}, "action_id": "a"}
        for bad in ({**view, "title": {"type": "plain_text", "text": "x" * 25}}, {**view, "blocks": [ok] * 101},
                    {**view, "blocks": [{**ok, "block_id": "a"}] * 2}, {**view, "private_metadata": "x" * 3001},
                    {**view, "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": ""}}]},
                    {**view, "blocks": [{"type": "actions", "elements": [button, button]}]},
                    {**view, "blocks": [{"type": "actions", "elements": []}]},
                    {**view, "blocks": [{**ok, "accessory": {**button, "text": {"type": "plain_text", "text": "x" * 76}}}]},
                    {**view, "blocks": [slack_modals._input("a", "A", {"type": "plain_text_input", "action_id": "v"})]}):
            with self.assertRaises(AssertionError):
                check_view(bad)
        with self.assertRaises(AssertionError):
            check_message({"text": "Hi", "blocks": [ok] * 51})


# ---------- organizations to look at ----------

class SlackCase(TestCase):
    SECRET = "shh"
    _signed = SlackOnboardingTests._signed

    def setUp(self):
        self.calls = []
        self.replies = []
        self.people = []  # the workspace: [(id, name)]
        admin_home._OPENED.clear()
        for target in ("api.card_image.png_for", "api.licence_image.png_for"):
            p = patch(target)
            p.start()
            self.addCleanup(p.stop)
        self.counter = 0

    def _fake(self, method, token, *, json=None, params=None):
        self.calls.append((method, json or params))
        if method == "users.info":
            uid = (params or {}).get("user")
            return {"ok": True, "user": {"id": uid, "tz_offset": 0, "profile": {
                "email": f"{uid.lower()}@harbour.example", "real_name": f"Person {uid}"}}}
        if method == "users.list":
            return {"ok": True, "members": [{"id": uid, "profile": {"real_name": name}} for uid, name in self.people]}
        if method == "conversations.members":
            return {"ok": True, "members": []}
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": "D7"}}
        if method in ("views.open", "views.push", "views.update"):
            return {"ok": True, "view": {"id": "V1"}}
        return {"ok": True, "ts": "1.1"}

    def make(self, sector="company", plan="basic", team="T9", seats=20) -> Organization:
        org = make_org(name="Harbour Foods" if sector == "company" else "Riverside Hospital", slack_team_id=team,
                       slack_channel_id="C42", slack_bot_user_id="UBOT", slack_bot_token=encrypt_token("xoxb-t"),
                       plan=plan, seats_purchased=seats, slack_home_message_ts="5.5")
        if sector == "hospital":
            editions.set_sector(org, "hospital")
        return org

    def person(self, org, uid, name, role=LEARNER, **more) -> AIDLUser:
        extra = {"slack_onboarded_at": timezone.now()} if role == LEARNER else {}
        return make_user(org, role=role, microsoft_id=f"slack:{org.slack_team_id}:{uid}", full_name=name, **{**extra, **more})

    def ready(self, org) -> None:
        """Everything approved and the programme running."""
        a = aup_store.answers(org)
        for n in pc.available(org):
            pc.approve(org, None, n, a, deliver=False)
        for item in card_approval.ONBOARDING:
            card_approval.approve_onboarding(org, item, None)
        admin_setup.update(org, flow_started=timezone.now().isoformat())
        org.refresh_from_db()

    def combos(self):
        for i, (sector, plan) in enumerate((s, p) for s in SECTORS for p in PLANS):
            with self.subTest(sector=sector, plan=plan):
                org = self.make(sector, plan, team=f"T{i}")
                yield org, self.person(org, "U1", "Priya Shah", ADMIN)

    # one press, one submission, as Slack sends them

    def press(self, user, action_id, value="x", *, view=None, team="T9", **action):
        self.calls.clear()
        payload = {"type": "block_actions", "team": {"id": team}, "user": {"id": user, "team_id": team}, "trigger_id": "TR",
                   "channel": {"id": "C42"}, "response_url": "https://hooks.example/r",
                   "actions": [{"action_id": action_id, "value": value, **action}]}
        if view:
            payload["view"] = {"id": "V1", "type": "modal", **view}
        with patch("api.slack_interactions._reply", side_effect=lambda url, **kw: self.replies.append(kw)):
            resp = self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                                "application/x-www-form-urlencoded")
        self.assertEqual(resp.status_code, 200)
        for v in self.views():
            check_view(v)
        return resp

    def submit(self, user, view, values, *, team="T9"):
        self.calls.clear()
        payload = {"type": "view_submission", "team": {"id": team}, "user": {"id": user, "team_id": team},
                   "view": {"id": "V1", **view, "state": {"values": values}}}
        resp = self._signed("/api/slack/interactions/", urlencode({"payload": json.dumps(payload)}),
                            "application/x-www-form-urlencoded")
        self.assertEqual(resp.status_code, 200)
        out = json.loads(resp.content) if resp.content else {}
        if out.get("view"):
            check_view(out["view"])
        for block in out.get("errors") or {}:  # Slack drops an error for a block that isn't there
            self.assertIn(block, [b.get("block_id") for b in view["blocks"]])
        return out

    def views(self) -> list:
        return [b["view"] for m, b in self.calls if m.startswith("views.") and m != "views.publish"]

    def shown(self) -> str:
        views = [v for v in self.views() if v.get("callback_id") != "aidl_loading"]
        return json.dumps(views[-1], ensure_ascii=False) if views else ""


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def typed(value: str) -> dict:
    return {"v": {"value": value}}


def chose(value: str) -> dict:
    return {"v": {"selected_option": {"value": value} if value else None}}


# ---------- every screen, every edition, every plan ----------

class EveryScreenFitsTests(SlackCase):
    def _admin_screens(self, org, admin) -> None:
        d = build_admin_cards_context(admin)
        check_blocks(admin_home.admin_home_blocks(d, admin), 100, inputs=True)
        check_blocks(slack_blocks.admin_card_blocks(d, "home"), 50, inputs=False)
        check_blocks(admin_home.channel_blocks(org), 50, inputs=False)
        url = "https://aidl.example/plans?token=" + "x" * 400
        a = aup_store.answers(org)
        for view in (pcs.topics_view(org, {}), pcs.company_view(org, {}), slack_team.team_view(org, admin, {}),
                     slack_team.times_view(org, {}), slack_team.departments_view(org, {}),
                     slack_programme.lights_view(org, {}, url), slack_programme.library_view(org, {}, "data"),
                     slack_programme.progress_view(org, admin, {}, record_url=url, can_remind=True),
                     card_review_slack.review_view(org, 1), card_ack.alerts_view(org, admin, {}),
                     slack_modals.team_remove_view(org), slack_modals.add_admin_view(d, {}),
                     card_review_slack.preview_view(org, "onb|highway_code"), employee_flow.report_view(org),
                     employee_flow.tools_view(org), *(slack_programme.cards_view(org, {}, job) for job, _c in
                                                      editions.jobs(org) or [("", False)]),
                     *(slack_programme.stage_view(org, admin, key, {}) for key in slack_programme.STAGES)):
            check_view(view)
        for n in pc.topics(org):
            check_view(pcs.locked_view(org, n, {}, url) if pc.is_locked(org, n) else pcs.card_view(org, n, a, {}, when="day"))
            check_view(pcs.sent_view(org, n, {}))

    def test_before_and_after_the_start(self):
        for org, admin in self.combos():
            self._admin_screens(org, admin)
            members = [self.person(org, f"U{i}", f"Sam Okafor {i}", shift="n") for i in range(2, 5)]
            check_view(slack_team.person_view(org, admin, members[0], {}))
            self.ready(org)
            problem_reports.report(org, members[0], problem_reports.KINDS(org)[0][0])
            self._admin_screens(org, admin)

    def test_employee_cards(self):
        for org, _admin in self.combos():
            job = editions.jobs(org)[0][0] if editions.jobs(org) else ""
            m = self.person(org, "U2", "Jordan Ellis", job=job, department="IT")
            check_message(employee_flow.welcome(m, org))
            self.ready(org)
            for wrong in (False, True):
                if wrong:
                    for item in ("traffic_light", *(aup_store.point_item(n) for n in aup_store.required_points(org))):
                        check = quick_checks._find(m, org, item)
                        if check:
                            quick_checks.answer(m, org, item, (check["ok"] + 1) % len(check["options"]))
                for card in (employee_flow.welcome(m, org), employee_flow.avatar_step(m, org), employee_flow.provisional(m, org),
                             employee_flow.traffic(m, org), employee_flow.highway(m, org), employee_flow.avatar_card(m, org),
                             *(employee_flow.policy_card(m, org, n) for n in aup_store.required_points(org))):
                    check_message(card)
            check_blocks(admin_home.employee_home_blocks(m, org), 100, inputs=False)
            check_view(employee_flow.menu_view(m))
            licensing.acknowledge(m, "highway_code")
            licensing.acknowledge(m, "traffic_light", traffic_lights.version(org))
            for n, v in aup_store.required_points(org).items():
                licensing.acknowledge(m, aup_store.point_item(n), v)
            m.avatar_data = "x"
            m.save()
            self.assertEqual(licensing.issue_licence_if_ready(m, org), "issued")
            m.refresh_from_db()
            check_message(employee_flow.licence(m, org))
            check_view(employee_flow.share_view(m, org))
            check_blocks(admin_home.employee_home_blocks(m, org), 100, inputs=False)

    def test_a_policy_card_with_everything_ticked_and_typed(self):
        for sector in SECTORS:
            org = self.make(sector, "enterprise", team=f"T-{sector}")
            a = aup_store.answers(org)
            for q in aup_builder.bank(aup_store.policy_set(org))["questions"]:
                if q["type"] == "multi":
                    a["answers"][q["id"]] = [o["id"] for o in q["options"]]
                a["fills"].update({o["id"]: "words " * 20 for o in q["options"]})
            a["tools"] = [f"Tool number {i}" for i in range(12)]
            for n in pc.topics(org):
                with self.subTest(sector=sector, card=n):
                    check_view(pcs.card_view(org, n, a, {}, when="day"))

    def test_a_team_of_300(self):
        for sector in SECTORS:
            with self.subTest(sector=sector):
                org = self.make(sector, "enterprise", team=f"T-{sector}", seats=400)
                admin = self.person(org, "U1", "Priya Shah", ADMIN)
                programme.set_departments(org, [f"Department number {i} of the organization" for i in range(40)])
                depts, jobs = programme.departments(org), [j for j, _c in editions.jobs(org)] or [""]
                now = timezone.now()
                AIDLUser.objects.bulk_create([AIDLUser(
                    organization_id=str(org.pk), role=LEARNER, microsoft_id=f"slack:{org.slack_team_id}:M{i}",
                    email=f"m{i}@big.example", full_name=f"Alexandra Montgomery-Featherstonehaugh {i:03}",
                    department=depts[i % 40], leads_department=i < 40, job=jobs[i % len(jobs)], slack_onboarded_at=now,
                    licence_issued=i % 3 == 0, licence_number=f"AIDL-1000-{i:04}" if i % 3 == 0 else "",
                    licence_issued_at=now, licence_expires_at=now + timedelta(days=-1 if i % 9 == 0 else 200))
                    for i in range(300)])
                self.ready(org)
                people = list(programme.team(org, admin))
                self.assertEqual(len(people), 300)
                for m in people[:30]:
                    ProblemReport.objects.create(organization_id=str(org.pk), user_id=str(m.pk),
                                                 kind=problem_reports.KINDS(org)[0][0])
                self._admin_screens(org, admin)
                for page in (1, 2, 20, 99):
                    check_view(slack_team.team_view(org, admin, {"page": page}))
                view = slack_programme.stage_view(org, admin, "new", {}, 2)
                check_view(view)
                self.assertIn("aidl_stage_prev", dump(view))
                with self.assertNumQueries(self._queries(org, admin, 30)):  # not one query a person
                    slack_programme.progress_view(org, admin, {}, can_remind=True)
                everyone = [(f"W{i}", f"Worker {i}") for i in range(300)]
                check_view(slack_modals.add_people_view({}, {"plan": {}}, everyone, [u for u, _n in everyone], 1))

    def _queries(self, org, admin, most: int) -> int:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection, ) as seen:
            slack_programme.progress_view(org, admin, {}, can_remind=True)
        self.assertLess(len(seen), most)
        return len(seen)


# ---------- setting up ----------

class SetupTests(SlackCase):
    def setUp(self):
        super().setUp()
        self.org = self.make("company", "basic")
        self.admin = self.person(self.org, "U1", "Priya Shah", ADMIN)

    def test_the_edition_can_change_until_a_card_is_approved(self):
        home = dump(admin_home.admin_home_blocks(build_admin_cards_context(self.admin), self.admin))
        self.assertIn("Use the hospital edition", home)
        self.press("U1", "aidl_edition", "hospital")
        self.org.refresh_from_db()
        self.assertEqual(self.org.sector, "hospital")
        self.assertEqual(aup_store.policy_set(self.org), "hospital")
        a = aup_store.answers(self.org)["answers"]
        best = aup_builder.recommended_answers("hospital")
        self.assertEqual({k: a.get(k) for k in best}, best)              # what the button's question says
        self.press("U1", "aidl_edition", "school")                      # not one of the choices
        self.org.refresh_from_db()
        self.assertEqual(self.org.sector, "hospital")
        card_approval.approve_onboarding(self.org, "highway_code", self.admin)
        self.assertIsNone(slack_programme.edition_block(self.org))
        self.press("U1", "aidl_edition", "company")                     # an old button explains itself
        self.org.refresh_from_db()
        self.assertEqual(self.org.sector, "hospital")
        self.assertIn("already approved", dump(self.replies))

    def test_start_waits_for_what_only_the_company_can_fill_in(self):
        self.person(self.org, "U2", "Jordan Ellis")
        a = aup_store.answers(self.org)
        for n in pc.topics(self.org):
            pc.approve(self.org, None, n, a, deliver=False)
        for item in card_approval.ONBOARDING:
            card_approval.approve_onboarding(self.org, item, None)
        self.org.refresh_from_db()
        needs = pc.needs(self.org)
        self.assertTrue(needs)
        d = build_admin_cards_context(self.admin)
        for blocks in (admin_home.admin_home_blocks(d, self.admin), slack_blocks.admin_card_blocks(d, "home")):
            self.assertNotIn("aidl_send_item", dump(blocks))
            self.assertIn(needs[0]["text"], dump(blocks))
        self.press("U1", "aidl_send_item", "flow")  # an older message's button
        self.org.refresh_from_db()
        self.assertFalse(admin_setup.started(self.org))
        self.assertIn(needs[0]["text"], dump(self.replies) + dump(self.calls))

    def test_approve_the_recommended_cards_at_once(self):
        self.press("U1", "aidl_policy_open", "policy")
        self.assertIn("aidl_pc_all", self.shown())
        view = pcs.topics_view(self.org, {})
        n = len(pcs.to_approve(self.org, aup_store.answers(self.org)))
        self.assertIn(f"Approve all {n} recommended cards", dump(view))
        self.press("U1", "aidl_pc_all", "all", view=view)
        self.org.refresh_from_db()
        self.assertEqual(len(aup_store.cards(self.org)), n)

    def test_a_question_goes_back_to_the_recommendation(self):
        best = aup_builder.recommended_answers(aup_store.policy_set(self.org))
        q, other = next((q, o["id"]) for q in aup_builder.bank(aup_store.policy_set(self.org))["questions"]
                        if q["type"] == "single" and not q["show_if"] for o in q["options"] if o["id"] != best.get(q["id"]))
        n = q["section"]
        a = aup_store.answers(self.org)
        a["answers"][q["id"]] = other
        aup_store.save_answers(self.org, a["answers"], a["fills"], a["tools"])
        view = pcs.card_view(self.org, n, aup_store.answers(self.org), {})
        self.assertIn("aidl_pc_reset", dump(view))
        self.press("U1", "aidl_pc_reset", q["id"], view=view)
        self.org.refresh_from_db()
        self.assertEqual(aup_store.answers(self.org)["answers"][q["id"]], best[q["id"]])

    def test_a_card_that_did_not_change_is_not_sent_again(self):
        self.ready(self.org)
        n = pc.topics(self.org)[0]
        before = aup_store.card(self.org, n)["version"]
        view = pcs.card_view(self.org, n, aup_store.answers(self.org), {})
        out = self.submit("U1", view, {"when": chose("today")})
        self.org.refresh_from_db()
        self.assertEqual(aup_store.card(self.org, n)["version"], before)
        self.assertIn("Nothing changed", dump(out))

    def test_own_data_types_on_the_traffic_light(self):
        self.press("U1", "aidl_tl_open", "lights")
        self.assertIn("Add your own data types", self.shown())
        view = slack_programme.lights_view(self.org, {})
        words = {"light_r": typed("Merger plans"), "light_a": typed("Supplier prices"), "light_g": typed("Merger plans")}
        self.assertIn("errors", self.submit("U1", view, words))      # in two colours at once
        self.submit("U1", view, {**words, "light_g": typed("")})
        self.org.refresh_from_db()
        self.assertTrue(card_approval.is_approved(self.org, "traffic_light"))
        self.assertIn("Merger plans", dump(traffic_lights.own(self.org)))

    def test_the_trial_keeps_the_standard_traffic_light(self):
        org = self.make("company", "trial", team="T2")
        self.person(org, "U1", "Lena Fischer", ADMIN)
        view = slack_programme.lights_view(org, {})
        self.assertNotIn("light_r", dump(view))
        self.submit("U1", view, {"light_r": typed("Merger plans")}, team="T2")
        org.refresh_from_db()
        self.assertTrue(card_approval.is_approved(org, "traffic_light"))
        self.assertNotIn("Merger plans", dump(traffic_lights.own(org)))

    def test_card_times_and_departments(self):
        view = slack_team.times_view(self.org, {})
        self.submit("U1", view, {f"time_{k}": {"v": {"selected_time": "07:30"}} for k, _l, _w in programme.shifts(self.org)})
        self.org.refresh_from_db()
        self.assertEqual({w for _k, _l, w in programme.shifts(self.org)}, {"07:30"})
        self.person(self.org, "U2", "Jordan Ellis", department=programme.departments(self.org)[0])
        view = slack_team.departments_view(self.org, {})
        self.assertIn("errors", self.submit("U1", view, {"names": typed("Kitchen")}))  # someone works in one of the others
        self.submit("U1", view, {"names": typed("\n".join([*programme.departments(self.org), "Kitchen"]))})
        self.org.refresh_from_db()
        self.assertIn("Kitchen", programme.departments(self.org))

    def test_a_fourth_popup_takes_the_place_of_the_third(self):
        """Slack allows three on top of each other."""
        view = pcs.topics_view(self.org, {})
        for stack, method in (({}, "views.push"), ({"root_view_id": "V0", "previous_view_id": "V0"}, "views.push"),
                              ({"root_view_id": "V0", "previous_view_id": "V8"}, "views.update")):
            self.press("U1", "aidl_aup_upload_open", "upload", view={**view, **stack})
            how, body = next((m, b) for m, b in self.calls if m.startswith("views."))
            self.assertEqual(how, method)
            self.assertEqual(body.get("view_id"), "V1" if stack.get("previous_view_id") == "V8" else None)
            self.assertIn("aidl_aup_upload", self.shown())

    def test_upgrade_plan_keeps_its_button(self):
        org = self.make("company", "trial", team="T2")
        admin = self.person(org, "U1", "Lena Fischer", ADMIN)
        d = build_admin_cards_context(admin)
        for blocks in (admin_home.admin_home_blocks(d, admin), slack_blocks.admin_card_blocks(d, "home")):
            self.assertIn("⬆️ Upgrade plan", dump(blocks))
        with self.settings(FRONTEND_URL="https://aidl.example"):
            self.press("U1", "aidl_upgrade", "upgrade", team="T2")
        self.assertIn("https://aidl.example/plans?token=", dump(self.replies) + dump(self.calls))


# ---------- who may do what ----------

class PermissionTests(SlackCase):
    def setUp(self):
        super().setUp()
        self.org = self.make("hospital", "basic")
        self.a, self.b = programme.departments(self.org)[:2]
        self.admin = self.person(self.org, "U1", "Priya Shah", ADMIN)
        self.lead = self.person(self.org, "U2", "Jordan Ellis", department=self.a, leads_department=True)
        self.own = self.person(self.org, "U3", "Sam Okafor", department=self.a)
        self.other = self.person(self.org, "U4", "Meera Nair", department=self.b)
        self.ready(self.org)

    ADMIN_ONLY = ("aidl_edition", "aidl_tl_open", "aidl_times_open", "aidl_departments_open", "aidl_plan_cards_open",
                  "aidl_library_open", "aidl_policy_open", "aidl_policy_topic", "aidl_pc_all", "aidl_cards_review",
                  "aidl_send_item", "aidl_remind_item", "aidl_upgrade", "aidl_open_add-admin", "aidl_team_manage",
                  "aidl_delete_request")
    LEAD_TOO = ("aidl_team_open", "aidl_person_open", "aidl_progress_open", "aidl_stage_open", "aidl_report_close",
                "aidl_team_remind", "aidl_add_people", "aidl_member_remove")

    def _before(self):
        self.org.refresh_from_db()
        return (self.org.aup_data, self.org.sector, self.org.setup_state,
                sorted(AIDLUser.objects.filter(slack_left_at__isnull=True).values_list("full_name", "role", "department")))

    def test_a_learner_cannot_use_an_admins_button(self):
        report = problem_reports.report(self.org, self.own, problem_reports.KINDS(self.org)[0][0])
        values = {"aidl_person_open": str(self.other.pk), "aidl_member_remove": str(self.other.pk), "aidl_edition": "company",
                  "aidl_report_close": str(report.pk), "aidl_policy_topic": "1", "aidl_stage_open": "new"}
        before = self._before()
        for uid, actions in (("U3", self.ADMIN_ONLY + self.LEAD_TOO), ("U2", self.ADMIN_ONLY)):  # a learner, then a lead
            for action_id in actions:
                for view in (None, {"callback_id": slack_team.TEAM, "private_metadata": "{}"}):
                    with self.subTest(uid=uid, action=action_id, in_popup=bool(view)):
                        self.press(uid, action_id, values.get(action_id, "x"), view=view)
                        self.assertEqual(self.views(), [])           # no popup opens or changes
                        self.assertNotIn("plans?token=", dump(self.calls))
                        self.assertFalse([m for m, _b in self.calls if m in ("chat.postMessage", "conversations.kick")])
                        self.assertEqual(self._before(), before)
        report.refresh_from_db()
        self.assertIsNone(report.closed_at)

    def test_a_learner_cannot_send_an_admins_popup(self):
        before = self._before()
        n = pc.topics(self.org)[0]
        views = ((slack_team.person_view(self.org, self.admin, self.other, {}), {"shift": chose("n"), "access": chose("admin")}),
                 (slack_team.times_view(self.org, {}), {"time_d": {"v": {"selected_time": "03:00"}}}),
                 (slack_team.departments_view(self.org, {}), {"names": typed("Nobody")}),
                 (slack_programme.lights_view(self.org, {}), {"light_r": typed("Mine")}),
                 (pcs.card_view(self.org, n, aup_store.answers(self.org), {}), {"when": chose("today")}),
                 (slack_modals.add_people_view({}, {"plan": {}}, [("U8", "Lena")]), {"people_0": {"v": {
                     "selected_options": [{"value": "U8"}]}}}))
        for view, values in views:
            with self.subTest(view=view["callback_id"]):
                self.assertIn("errors", self.submit("U3", view, values))
                self.assertEqual(self._before(), before)

    def test_an_admin_without_the_permission(self):
        self.person(self.org, "U5", "Lena Fischer", ADMIN, perm_approve_apps=False)
        before = self._before()
        for action_id in ("aidl_tl_open", "aidl_times_open", "aidl_team_open"):
            self.press("U5", action_id)
            self.assertIn("permissions don't include this", self.shown())
        self.assertIn("errors", self.submit("U5", slack_programme.lights_view(self.org, {}), {"light_r": typed("Mine")}))
        self.assertEqual(self._before(), before)

    def test_the_organization_comes_from_the_workspace(self):
        elsewhere = self.make("company", "basic", team="T2")
        self.person(elsewhere, "U1", "Omar Farouk", ADMIN)
        stranger = self.person(elsewhere, "U7", "Ines Costa")
        # an admin of T2 names someone from T9, and the other way round
        self.press("U1", "aidl_person_open", str(self.other.pk), team="T2")
        self.assertNotIn("Meera Nair", dump(self.calls))
        for uid, team, target in (("U1", "T2", self.other), ("U1", "T9", stranger)):
            for view in (None, {"callback_id": slack_team.PERSON, "private_metadata": "{}"}):
                self.press(uid, "aidl_member_remove", str(target.pk), view=view, team=team)
                target.refresh_from_db()
                self.assertIsNone(target.slack_left_at)
        view = slack_team.person_view(self.org, self.admin, self.other, {"org": str(self.org.pk)})
        self.assertIn("errors", self.submit("U1", view, {"shift": chose("n")}, team="T2"))
        self.other.refresh_from_db()
        self.assertNotEqual(self.other.shift, "n")

    def test_a_lead_sees_and_manages_only_their_department(self):
        home = dump(admin_home.employee_home_blocks(self.lead, self.org))
        self.assertIn(f"You lead {self.a}", home)
        self.assertNotIn("aidl_team_open", dump(admin_home.employee_home_blocks(self.own, self.org)))
        self.press("U2", "aidl_team_open", "team")
        self.assertIn("Sam Okafor", self.shown())
        self.assertNotIn("Meera Nair", self.shown())
        view = json.loads(self.shown())
        view["private_metadata"] = json.dumps({"dept": self.b})      # a changed popup changes nothing
        self.press("U2", "aidl_team_next", "1", view=view)
        self.assertNotIn("Meera Nair", dump(self.calls))
        self.submit("U2", view, {"q_0": typed("Meera")})
        self.press("U2", "aidl_progress_dept", view={"callback_id": slack_programme.PROGRESS, "private_metadata": "{}"},
                   selected_option={"value": self.b})
        self.assertNotIn(self.b, dump(self.calls))
        self.press("U2", "aidl_stage_open", "new", view={"callback_id": slack_programme.PROGRESS,
                                                         "private_metadata": json.dumps({"dept": self.b})})
        self.assertIn("Sam Okafor", self.shown())
        self.assertNotIn("Meera Nair", dump(self.calls))

    def test_a_lead_changes_only_their_own_people(self):
        view = slack_team.person_view(self.org, self.lead, self.own, {})
        for block in ("department", "access"):
            self.assertNotIn(block, [b.get("block_id") for b in view["blocks"]])
        nurse = editions.jobs(self.org)[1][0]
        self.submit("U2", view, {"job": chose(nurse), "shift": chose("n"), "department": chose(self.b), "access": chose("admin")})
        self.own.refresh_from_db()
        self.assertEqual((self.own.job, self.own.shift, self.own.department, self.own.role), (nurse, "n", self.a, LEARNER))
        theirs = {**view, "private_metadata": json.dumps({"user_id": str(self.other.pk)})}
        self.assertIn("errors", self.submit("U2", theirs, {"shift": chose("n")}))
        self.other.refresh_from_db()
        self.assertNotEqual(self.other.shift, "n")
        popup = {"callback_id": slack_team.PERSON, "private_metadata": "{}"}
        self.press("U2", "aidl_member_remove", str(self.other.pk), view=popup)
        self.other.refresh_from_db()
        self.assertIsNone(self.other.slack_left_at)
        self.press("U2", "aidl_member_remove", str(self.own.pk), view=popup)
        self.own.refresh_from_db()
        self.assertIsNotNone(self.own.slack_left_at)

    def test_a_lead_adds_people_to_their_own_department(self):
        self.people = [("U8", "Lena Fischer"), ("U4", "Meera Nair")]
        view = slack_modals.add_people_view({}, {"plan": {}}, self.people)
        pick = lambda uid: {"people_0": {"v": {"selected_options": [{"value": uid}]}}}  # noqa: E731
        self.assertIn(self.b, dump(self.submit("U2", view, pick("U4"))["errors"]))
        self.submit("U2", view, pick("U8"))
        self.assertEqual(AIDLUser.objects.get(microsoft_id="slack:T9:U8").department, self.a)

    def test_a_lead_closes_and_reminds_only_their_own(self):
        kind = problem_reports.KINDS(self.org)[0][0]
        mine, theirs = (problem_reports.report(self.org, p, kind) for p in (self.own, self.other))
        popup = {"callback_id": slack_programme.PROGRESS, "private_metadata": "{}"}
        for r in (mine, theirs):
            self.press("U2", "aidl_report_close", str(r.pk), view=popup)
            r.refresh_from_db()
        self.assertIsNotNone(mine.closed_at)
        self.assertIsNone(theirs.closed_at)
        self.press("U2", "aidl_team_remind", view=popup)
        told = {b["channel"] for m, b in self.calls if m == "chat.postMessage"}
        self.assertIn("U3", told)
        self.assertNotIn("U4", told)

    def test_the_audit_record(self):
        url = "/api/slack/cards/admin/coverage.csv"

        def get(user):
            return self.client.get(url, {"file": "audit", "token": create_access_token(user)})

        self.assertIn("Meera Nair", get(self.admin).content.decode())
        body = get(self.lead).content.decode()
        self.assertIn("Sam Okafor", body)
        self.assertNotIn("Meera Nair", body)
        self.assertEqual(get(self.own).status_code, 401)
        self.assertEqual(self.client.get(url, {"file": "audit"}).status_code, 401)
        self.assertEqual(self.client.get(url, {"token": create_access_token(self.lead)}).status_code, 401)  # the admins' file

    def test_an_admin_moves_people_and_names_a_lead(self):
        view = slack_team.person_view(self.org, self.admin, self.own, {})
        out = self.submit("U1", view, {"shift": chose("d"), "department": chose(""), "access": chose("lead"), "job": chose("")})
        self.assertEqual(list(out["errors"]), ["department"])        # a lead needs a department
        self.submit("U1", view, {"shift": chose("d"), "department": chose(self.b), "access": chose("lead"), "job": chose("")})
        self.own.refresh_from_db()
        self.assertEqual((self.own.department, self.own.leads_department), (self.b, True))
        self.submit("U1", view, {"shift": chose("d"), "department": chose(self.b), "access": chose("admin"), "job": chose("")})
        self.own.refresh_from_db()
        self.assertEqual(self.own.role, ADMIN)


# ---------- the employee's cards ----------

class EmployeeTests(SlackCase):
    def setUp(self):
        super().setUp()
        self.org = self.make("company", "basic")
        self.admin = self.person(self.org, "U1", "Priya Shah", ADMIN)
        self.member = self.person(self.org, "U2", "Jordan Ellis")
        self.ready(self.org)

    def test_the_right_answer_is_not_in_the_message(self):
        for sector in SECTORS:
            org = self.org if sector == "company" else self.make("hospital", "basic", team="T2")
            m = self.member
            if sector == "hospital":
                m = self.person(org, "U2", "Jordan Ellis")
                self.ready(org)
            for item in ("traffic_light", *(aup_store.point_item(n) for n in aup_store.required_points(org))):
                check = quick_checks._find(m, org, item)
                if check is None:
                    continue
                with self.subTest(sector=sector, item=item):
                    card = employee_flow.traffic(m, org) if item == "traffic_light" else \
                        employee_flow.policy_card(m, org, int(item[4:]))
                    text = dump(card)
                    self.assertNotIn(check["why"], text)
                    rows = [e for a in card["attachments"] for b in a["blocks"] for e in b.get("elements") or []
                            if e.get("action_id") == "aidl_quick_check"]
                    self.assertEqual(len(rows), len(check["options"]))
                    self.assertEqual({e["value"] for e in rows}, {f"{item}|{i}" for i in range(len(rows))})
                    self.assertEqual(len({(e.get("style"), len(e)) for e in rows}), 1)  # all alike
                    self.assertNotIn('"aidl_flow_tl"' if item == "traffic_light" else '"✅ I agree"', text)

    def test_got_it_waits_for_the_right_answer(self):
        ok = quick_checks._find(self.member, self.org, "traffic_light")["ok"]
        ver = traffic_lights.version(self.org)
        self.press("U2", "aidl_flow_tl", ver)                        # replayed before answering
        self.press("U2", "aidl_ack_traffic_light", "traffic_light")  # and an old dashboard's button
        self.assertNotIn("traffic_light", licensing.acknowledged_items(self.member, self.org))
        self.assertIn("aidl_quick_check", dump(self.calls))           # it brings the card with the question
        self.press("U2", "aidl_quick_check", f"traffic_light|{(ok + 1) % 3}")
        self.member.refresh_from_db()
        self.assertFalse(quick_checks.passed(self.member, self.org, "traffic_light"))
        self.press("U2", "aidl_quick_check", f"traffic_light|{ok}")
        self.press("U2", "aidl_flow_tl", ver)
        self.member.refresh_from_db()
        self.assertIn("traffic_light", licensing.acknowledged_items(self.member, self.org))

    def test_report_a_problem_and_the_approved_tools(self):
        self.press("U2", "aidl_report_open", "report")
        self.assertIn("aidl_report_send", self.shown())
        kind = problem_reports.KINDS(self.org)[0][0]
        view = employee_flow.report_view(self.org)
        self.press("U2", "aidl_report_send", kind, view=view)
        self.press("U2", "aidl_report_send", "made up", view=view)
        row = ProblemReport.objects.get()
        self.assertEqual((row.user_id, row.kind, row.organization_id), (str(self.member.pk), kind, str(self.org.pk)))
        self.press("U2", "aidl_tools_open", "tools")
        self.assertTrue(self.shown())

    def test_no_number_of_cards_is_written_by_hand(self):
        for sector, plan in (("company", "basic"), ("hospital", "basic")):
            org = self.make(sector, plan, team=f"T-{sector}")
            admin = self.person(org, "U1", "Lena Fischer", ADMIN)
            total = aup_store.point_count(org)
            d = build_admin_cards_context(admin)
            for shown in (pcs.topics_view(org, {}), slack_blocks.admin_card_blocks(d, "home"), pcs.position(org, 1)):
                self.assertNotRegex(dump(shown), r"\b(of|all) 14\b" if total != 14 else r"\b(of|all) 13\b")


@override_settings(SLACK_REPLY_SYNC=True)
class ResetTests(SlackCase):
    def test_reset_clears_where_people_work_and_their_reports(self):
        from io import StringIO

        from django.core.management import call_command

        org = self.make("hospital", "basic")
        m = self.person(org, "U2", "Jordan Ellis", department=programme.departments(org)[0], leads_department=True,
                        job=editions.jobs(org)[0][0], shift="n", quick_checks='{"traffic_light": {"first": true}}')
        problem_reports.report(org, m, problem_reports.KINDS(org)[0][0])
        with patch("api.slack_client.slack_api", side_effect=self._fake):
            call_command("reset_slack_progress", "--team", "T9", "--confirm", stdout=StringIO())
        m.refresh_from_db()
        self.assertEqual((m.department, m.job, m.leads_department, m.quick_checks), ("", "", False, ""))
        self.assertFalse(ProblemReport.objects.exists())
