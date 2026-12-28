"""The AI policy questions (data/ai_policy_bank.json) beside the classic ones: which organization gets which set,
the bank itself, "Your policy will say" / "Check this", schools, uploads, card images and the question API."""

import json
import re
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from . import aup_builder as b, aup_store, aup_upload, card_image, policy_cards as pc
from .auth_jwt import create_access_token
from .models import AIDLUser, AupUpload
from .tests import AUP_BASE, AUP_FILLS, make_org, make_user
from .tests_trial import trial_org

EMAIL = "it-help@meridian.example"


def ai_answers(org=None, **changes) -> dict:
    """The recommended answers, with the one detail an admin has to type."""
    a = {**b.recommended_answers(b.AI), "0.1": "Meridian Freight", "0.2": "Meridian Freight", **changes}
    return {"answers": a, "fills": {"n12.2.a": EMAIL}, "tools": ["Claude Team", "Google Gemini"]}


def classic_answers() -> dict:
    return {"answers": {**b.recommended_answers(), **AUP_BASE}, "fills": dict(AUP_FILLS), "tools": ["ChatGPT Enterprise"]}


def q(qid):
    return b.question(qid)


class BankTests(SimpleTestCase):
    def setUp(self):
        self.bank = b.bank(b.AI)
        self.asked = [x for x in self.bank["questions"] if x["section"]]

    def test_14_topics_each_with_questions(self):
        self.assertEqual([s["no"] for s in self.bank["sections"]], list(range(15)))
        for s in self.bank["sections"][1:]:
            self.assertTrue(s["title"] and s["icon"] and s["intro"], s["no"])
            self.assertIn(s["layout"], ("A", "B", "C", "D"))
            self.assertTrue([x for x in self.asked if x["section"] == s["no"]], s["no"])

    def test_24_question_cards_all_used_by_their_topic(self):
        cards = {x["card"] for x in self.asked}
        self.assertEqual(cards, {str(n) for n in range(1, 19)} | set("ABCDEF"))
        for s in self.bank["sections"][1:]:
            self.assertEqual(set(s["cards"]), {x["card"] for x in self.asked if x["section"] == s["no"]})

    def test_ids_are_unique_and_say_their_topic(self):
        ids = [x["id"] for x in self.bank["questions"]]
        options = [o["id"] for x in self.asked for o in x["options"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(options), len(set(options)))
        for x in self.asked:
            self.assertTrue(x["id"].startswith(f"n{x['section']}."), x["id"])
            self.assertTrue(all(o["id"].startswith(x["id"] + ".") for o in x["options"]), x["id"])
        classic = {x["id"] for x in b.bank()["questions"]}
        self.assertEqual(set(ids) & classic, {"0.1", "0.2"})

    def test_slack_limits(self):
        for x in self.asked:
            for o in x["options"]:
                self.assertLessEqual(len(o["text"]), 75, o["id"])
            self.assertLessEqual(len(x["help"]), 150, x["id"])

    def test_show_if_rules_point_at_a_real_answer_of_an_earlier_question(self):
        order = [x["id"] for x in self.bank["questions"]]
        for x in self.asked:
            if not x["show_if"]:
                continue
            m = re.match(r"^(\S+) is (?:not )?'(.+)'$", x["show_if"])
            self.assertTrue(m, x["show_if"])
            self.assertLess(order.index(m[1]), order.index(x["id"]))
            self.assertIn(m[2], [o["text"] for o in q(m[1])["options"]])
            b.is_visible(x, b.recommended_answers(b.AI))  # the engine can read the rule

    def test_every_answer_writes_a_sentence(self):
        fill = "our own words"
        for x in self.asked:
            if x["type"] == "multi":
                self.assertIn("{%s}" % x["id"], x["template"])
            for o in x["options"]:
                value = [o["id"]] if x["type"] == "multi" else o["id"]
                text = b.clause(x, {b.SET_KEY: b.AI, "0.1": "Acme", x["id"]: value}, {o["id"]: fill})
                self.assertTrue(text.endswith("."), o["id"])
                self.assertNotIn("{", text)
                if b._needs_fill(x, o):
                    self.assertIn(fill, text.lower())

    def test_recommended_answers_are_complete_but_for_the_report_address(self):
        a = ai_answers()
        self.assertEqual(b.validate(a["answers"], {}), {"n12.2": "Please fill in: address, channel, link or number."})
        for n in pc.TOPICS:
            self.assertEqual(pc.problems(n, a), {}, n)
            self.assertTrue(pc.lines(n, a), n)

    def test_free_topics_need_nothing_typed(self):
        a = {**ai_answers(), "fills": {}}
        for n in pc.FREE_TOPICS:
            self.assertEqual(pc.problems(n, a), {}, n)

    def test_classic_questions_are_unchanged_by_the_new_set(self):
        self.assertNotIn(b.SET_KEY, b.recommended_answers())
        self.assertEqual(b.bank()["sections"][0]["title"], "Organization Profile")


class ClauseAndWarningTests(SimpleTestCase):
    def test_clause(self):
        a = {b.SET_KEY: b.AI, "0.1": "Acme", "n1.1": "n1.1.b", "n6.1": "n6.1.x", "n12.2": ["n12.2.a", "n12.2.x"]}
        self.assertEqual(b.clause(q("n1.1"), a), "This is the AI policy of Acme, a public body.")
        self.assertEqual(b.clause(q("n6.1"), a), "")  # own words chosen, nothing typed yet
        self.assertEqual(b.clause(q("n6.1"), a, {"n6.1.x": "our IT desk"}), "Our IT desk approves new AI tools.")
        self.assertEqual(b.clause(q("n12.2"), a), "")
        self.assertEqual(b.clause(q("n12.2"), a, {"n12.2.x": "the front desk"}), "Reach them here: the front desk.")
        self.assertEqual(b.clause(q("n12.2"), a, {"n12.2.a": EMAIL}), f"Reach them here: email {EMAIL}.")
        self.assertEqual(b.clause(q("n1.3"), a), "")

    def test_half_typed_classic_answers_give_no_half_sentence(self):
        self.assertEqual(b.clause(b.question("9.2"), {"9.2": ["9.2.a"]}), "")
        self.assertIn(EMAIL, b.clause(b.question("9.2"), {"9.2": ["9.2.a"]}, {"9.2.a": EMAIL}))

    def test_details_that_are_missing_are_left_out_of_the_card(self):
        a = ai_answers()
        a["fills"] = {}
        self.assertNotIn("Reach them here", " ".join(pc.lines(12, a)))

    def test_warning_only_on_the_risky_answers(self):
        self.assertIn("approved list is safer", b.warning(q("n3.1"), {"n3.1": "n3.1.b"}))
        self.assertEqual(b.warning(q("n3.1"), {"n3.1": "n3.1.a"}), "")
        recommended = b.recommended_answers(b.AI)
        self.assertFalse([x["id"] for x in b.bank(b.AI)["questions"] if b.warning(x, recommended)])


@override_settings(POLICY_QUESTION_SET="ai")  # the "ai" questions; "final" is in tests_final_policy
class WhichSetTests(TestCase):
    def test_a_new_organization_gets_the_ai_questions(self):
        org = make_org(name="Meridian Freight", plan="basic")
        self.assertEqual(aup_store.policy_set(org), b.AI)
        self.assertEqual(b.set_of(aup_store.answers(org, with_tools=False)["answers"]), b.AI)
        self.assertEqual((pc.short(org, 5), pc.icon(org, 5)), ("Personal accounts & phones", "📱"))
        self.assertEqual(pc.trial_summary(org)["names"], ["Personal accounts & phones", "Check before you send"])
        self.assertEqual(pc.short(org, 99), "")

    def test_the_set_is_fixed_with_the_first_approved_card(self):
        for name, other in ((b.AI, b.CLASSIC), (b.CLASSIC, b.AI)):
            with override_settings(POLICY_QUESTION_SET=name):
                org = make_org(name=f"Org {name}", plan="basic")
                pc.approve(org, None, 8, aup_store.answers(org, with_tools=False), deliver=False)
            with override_settings(POLICY_QUESTION_SET=other):
                org.refresh_from_db()
                self.assertEqual(aup_store.policy_set(org), name)

    def test_drafts_alone_do_not_keep_an_organization_on_the_classic_questions(self):
        org = make_org(name="Drafts", plan="basic")
        a = classic_answers()
        aup_store.save_answers(org, a["answers"], a["fills"], a["tools"])
        self.assertEqual(aup_store.policy_set(org), b.AI)
        self.assertEqual(aup_store.answers(org)["answers"]["n5.1"], "n5.1.a")

    def test_classic_cards_stay_as_they_are(self):
        """Cards approved before there were two sets have no "set": same names, words, versions and pictures."""
        org = make_org(name="Acme Trading W.L.L.", plan="basic")
        a = classic_answers()
        with override_settings(POLICY_QUESTION_SET="classic"):
            for n in pc.TOPICS:
                pc.approve(org, None, n, a, deliver=False)
        data = json.loads(org.aup_data)
        del data["set"]
        org.aup_data = json.dumps(data)
        org.save()
        before = {n: c["version"] for n, c in aup_store.cards(org).items()}

        self.assertEqual(aup_store.policy_set(org), b.CLASSIC)
        self.assertEqual([pc.short(org, n) for n in pc.TOPICS], list(pc.SHORT.values()))
        self.assertEqual([pc.icon(org, n) for n in pc.TOPICS], list(pc.ICONS.values()))
        self.assertEqual(before[5], aup_store.fingerprint(5, pc.SHORT[5], pc.lines(5, a)))
        saved = aup_store.answers(org)
        for n in pc.TOPICS:
            self.assertTrue(pc.card_rules(org, n, aup_store.card(org, n)["lines"]))
            pc.approve(org, None, n, saved, deliver=False)  # approving the same answers again: the same version
        self.assertEqual({n: c["version"] for n, c in aup_store.cards(org).items()}, before)

    def test_starting_over_gives_the_ai_questions(self):
        org = make_org(name="Again", plan="basic")
        with override_settings(POLICY_QUESTION_SET="classic"):
            pc.approve(org, None, 5, classic_answers(), deliver=False)
        aup_store.clear(org)
        self.assertEqual(aup_store.policy_set(org), b.AI)

    def test_retiring_paid_topics_keeps_the_free_ones(self):
        org = trial_org()
        for n in (5, 7, 8):
            pc.approve(org, None, n, ai_answers(), deliver=False)
        report = pc.retire_paid_topics(org, apply=True)
        self.assertEqual([t["title"] for t in report["topics"]], ["Red lights"])
        self.assertEqual(sorted(aup_store.cards(org)), [5, 8])
        self.assertEqual(aup_store.policy_set(org), b.AI)


@override_settings(POLICY_QUESTION_SET="ai")  # the "ai" questions; "final" is in tests_final_policy
class CardTests(TestCase):
    def setUp(self):
        self.org = make_org(name="Meridian Freight", plan="basic")
        self.a = ai_answers()

    def _approve(self, *ns):
        for n in ns or pc.TOPICS:
            pc.approve(self.org, None, n, self.a, deliver=False)

    def test_titles_layouts_and_lists(self):
        self._approve()
        self.assertEqual(aup_store.card(self.org, 4)["title"], "What goes into AI")
        self.assertEqual(card_image.alt_text("aup-4", self.org), "Policy card · What goes into AI")
        got = {n: card_image._layout(n, pc.card_rules(self.org, n, aup_store.card(self.org, n)["lines"]),
                                     pc.layout(self.org, n)) for n in pc.TOPICS}
        self.assertEqual(got, {s["no"]: s["layout"] for s in b.bank(b.AI)["sections"][1:]})
        rules = pc.card_rules(self.org, 1, aup_store.card(self.org, 1)["lines"])
        self.assertEqual(rules[1][:3], ("list", "This policy applies to",
                                        ["Employees", "Contractors and agency staff", "Interns and trainees"]))

    def test_every_card_draws_on_trial_and_paid(self):
        self._approve()
        for plan in ("trial", "basic"):
            self.org.plan = plan
            for n in pc.TOPICS:
                self.assertEqual(card_image.render(f"aup-{n}", self.org)[1:4], b"PNG")

    def test_one_choice_keeps_the_approved_sentence(self):
        self.a["answers"]["n10.2"] = ["n10.2.b"]
        self._approve(10)
        self.assertEqual(pc.card_rules(self.org, 10, aup_store.card(self.org, 10)["lines"])[-1],
                         ("text", "Never use one in these meetings: meetings with counsel."))

    def test_a_long_link_is_broken_into_lines_that_fit(self):
        from PIL import Image, ImageDraw

        d = ImageDraw.Draw(Image.new("RGB", (4, 4)))
        font = card_image._font("text", 17)
        link = "https://help.meridian.example/" + "report" * 30
        parts = card_image._break(d, link, font, 400)
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), link)
        self.assertTrue(all(d.textlength(p, font=font) <= 400 * card_image.S for p in parts))

    def test_approved_tools_are_on_card_3_and_follow_prohibited(self):
        from .models import RegisteredApp

        self._approve(3)
        lines = aup_store.card(self.org, 3)["lines"]
        self.assertIn("Approved AI tools: Claude Team and Google Gemini.", lines)
        before = card_image.version_for("aup-3", self.org)
        RegisteredApp.objects.create(organization_id=str(self.org.pk), name="Google Gemini", is_active=True,
                                     status=RegisteredApp.Status.REJECTED)
        self.assertIn("Approved AI tools: Claude Team.", pc.visible_lines(self.org, lines))
        self.assertNotEqual(card_image.version_for("aup-3", self.org), before)  # a new picture
        self.assertEqual(pc.problems(3, {**self.a, "tools": []}), {"tools": "Pick or paste at least one AI tool."})
        self.a["answers"]["n3.1"] = "n3.1.b"
        self.assertNotIn("Approved AI tools", " ".join(pc.lines(3, self.a)))

    def test_nuggets_use_the_cards_name(self):
        from . import nuggets

        self._approve(9)
        items = nuggets.series(self.org, "aup_9")
        self.assertEqual({i["title"] for i in items}, {"Say you used AI"})
        self.assertEqual(items[0]["points"][0], "It shaped a significant decision")
        self.assertEqual(card_image.alt_text("nug-aup_9-1", self.org), "Quick tip · Say you used AI")

    def test_slack_message_and_history_use_the_cards_name(self):
        from .employee_flow import policy_card, policy_left
        from .learner_progress import history
        from .licensing import acknowledge

        self._approve(8)
        member = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="slack:T9:U5")
        self.assertIn("🔍 Check before you send", json.dumps(policy_card(member, self.org, 8), ensure_ascii=False))
        self.assertIn("Check before you send", json.dumps(policy_left(member, self.org), ensure_ascii=False))
        acknowledge(member, "aup_8", aup_store.card_version(self.org, 8))
        self.assertEqual([r["title"] for r in history(member, self.org)], ["Policy card: Check before you send"])


@override_settings(POLICY_QUESTION_SET="ai")  # the "ai" questions; "final" is in tests_final_policy
class SchoolTests(TestCase):
    def test_school_questions_follow_the_kind_of_organisation(self):
        org = make_org(name="Green Valley School", plan="basic")
        ids = lambda: {x["id"] for x in pc.questions(6, aup_store.answers(org, with_tools=False)["answers"])}  # noqa: E731
        self.assertNotIn("n6.4", ids())
        aup_store.save_company(org, ["India"], "Education")
        self.assertEqual(aup_store.answers(org, with_tools=False)["answers"]["n1.1"], "n1.1.c")
        self.assertLessEqual({"n6.4", "n6.5"}, ids())
        self.assertIn("Pupils use AI only when a teacher says so.", pc.lines(6, aup_store.answers(org, with_tools=False)))

    def test_prefill_never_changes_an_answer(self):
        org = make_org(name="Green Valley School", plan="basic")
        aup_store.prefill(org, "n1.1", "n1.1.c")
        aup_store.prefill(org, "n1.1", "n1.1.b")
        self.assertEqual(aup_store.answers(org, with_tools=False)["answers"]["n1.1"], "n1.1.c")

    def test_the_automatic_school_policy_on_trial_and_paid(self):
        from integrations.google_classroom import onboarding

        for plan, count in (("trial", 2), ("basic", 14)):
            org = make_org(name=f"School {plan}", plan=plan)
            admin = make_user(org, email=f"head-{plan}@school.example")
            onboarding.save_details(org, admin, org.name, "200", "")
            a = onboarding.school_answers(org, admin)
            self.assertEqual((a["answers"]["n1.1"], a["fills"]["n12.2.a"]), ("n1.1.c", admin.email))
            self.assertNotIn("5.4", a["answers"])
            shown = onboarding.asks(org, a)
            self.assertEqual((shown["asks_storage"], shown["asks_report"], shown["asks_tools"]),
                             (False, plan == "basic", plan == "basic"))
            a = onboarding.with_fields(org, a, {"report": "help@school.example"})
            self.assertEqual(a["tools"], ["Google Gemini"])  # not on the form: kept
            self.assertEqual(onboarding.use_policy(org, admin, a), (count, []))
            org.refresh_from_db()
            self.assertEqual(len(aup_store.cards(org)), count)
            if plan == "basic":
                self.assertIn("help@school.example", " ".join(aup_store.card(org, 12)["lines"]))
                self.assertIn("Pupils", " ".join(aup_store.card(org, 6)["lines"]))

    def test_nothing_is_approved_without_a_report_address(self):
        from integrations.google_classroom import onboarding

        org = make_org(name="School", plan="basic")
        admin = make_user(org)
        a = onboarding.with_fields(org, onboarding.school_answers(org, admin), {"report": ""})
        count, problems = onboarding.use_policy(org, admin, a)
        self.assertEqual((count, problems),
                         (0, ["Report a problem: Please fill in: address, channel, link or number."]))
        self.assertEqual(aup_store.cards(org), {})


@override_settings(POLICY_QUESTION_SET="ai")  # the "ai" questions; "final" is in tests_final_policy
class WorkspacePanelTests(TestCase):
    def test_topic_shows_check_this_and_what_the_policy_says(self):
        from integrations.google_workspace import addon_policy

        org = make_org(name="Acme", plan="basic")
        admin = make_user(org, email="asha@acme.example")
        a = addon_policy.answers(org, admin)
        text = json.dumps(addon_policy.topic_card(org, 12, a), ensure_ascii=False)
        self.assertIn("🚨 Report a problem", text)
        self.assertIn("<b>Your policy will say:</b> Report it as soon as you notice.", text)
        self.assertIn('"value": "asha@acme.example"', text)
        self.assertNotIn("Check this", text)
        a["answers"]["n12.4"] = "n12.4.b"
        self.assertIn("<b>Check this:</b> If people fear trouble",
                      json.dumps(addon_policy.topic_card(org, 12, a), ensure_ascii=False))
        self.assertIn("Nothing. You can leave this empty.", json.dumps(addon_policy.topic_card(org, 1, a)))
        a["answers"]["n6.1"] = "n6.1.x"
        self.assertIn("Answer this to write the sentence.", json.dumps(addon_policy.topic_card(org, 6, a)))
        self.assertIn('"name": "tools"', json.dumps(addon_policy.topic_card(org, 3, a)))
        self.assertEqual(addon_policy.approve(admin, org, 12, a), "")
        self.assertIsNotNone(aup_store.card(org, 12))


@override_settings(POLICY_QUESTION_SET="ai")  # the "ai" questions; "final" is in tests_final_policy
class UploadSetTests(TestCase):
    def _upload(self, org, points):
        cards = [{"no": p["no"], "title": p["title"], "covered": True, "headline": "h", "summary": "Be careful.",
                  "do": [], "dont": [], "source_quote": "", "quote_verified": False} for p in points]
        return AupUpload.objects.create(organization_id=str(org.pk), organization_name=org.name, file_name="p.txt",
                                        file_type="txt", file_size=1, text="x", status=AupUpload.Status.READY,
                                        cards=json.dumps(cards))

    def test_the_prompt_asks_for_the_organizations_topics(self):
        answer = json.dumps({"cards": [{"no": n, "covered": True, "headline": "h", "summary": "s", "do": [], "dont": [],
                                        "source_quote": ""} for n in range(1, 15)]})
        org = make_org(name="New", plan="enterprise")
        old = make_org(name="Old", plan="enterprise")
        with override_settings(POLICY_QUESTION_SET="classic"):
            pc.approve(old, None, 5, classic_answers(), deliver=False)
        for o, title, name in ((org, "Red lights", b.AI), (old, b.bank()["sections"][7]["title"], b.CLASSIC)):
            up = AupUpload(organization_id=str(o.pk), organization_name=o.name, text="policy text")
            with patch("api.aup_upload.openai_ai.chat", return_value=answer) as chat:
                cards = aup_upload.generate(up)
            self.assertIn(f"7. {title}", chat.call_args.args[0][1]["content"])
            self.assertEqual(cards[6]["title"], title)
            self.assertEqual(aup_upload.cards_set(cards), name)

    def test_publishing_fixes_the_set_the_cards_were_written_for(self):
        org = make_org(name="New", plan="enterprise")
        aup_upload.publish(org, self._upload(org, aup_upload.point_titles(b.AI)), None)
        org.refresh_from_db()
        self.assertEqual(json.loads(org.aup_data)["set"], b.AI)
        self.assertEqual(aup_store.card(org, 7)["title"], "Red lights")

        early = make_org(name="Uploaded before the change", plan="enterprise")
        aup_upload.publish(early, self._upload(early, aup_upload.point_titles()), None)
        early.refresh_from_db()
        self.assertEqual(aup_store.policy_set(early), b.CLASSIC)
        self.assertEqual(aup_store.card(early, 7)["title"], pc.SHORT[7])

    def test_an_ai_policy_file_is_recognised(self):
        self.assertTrue(aup_upload._looks_like_aup("Our generative AI policy: staff check every answer."))
        self.assertFalse(aup_upload._looks_like_aup("Lunch menu for this week: soup, salad and pasta."))


@override_settings(POLICY_QUESTION_SET="ai")  # the "ai" questions; "final" is in tests_final_policy
class QuestionApiTests(TestCase):
    URL = "/api/aup/questions/"

    def _get(self, org=None, token=""):
        if org is not None:
            token = create_access_token(make_user(org))
        return self.client.get(self.URL, **({"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}))

    def test_the_callers_set(self):
        old = make_org(name="Old", plan="basic")
        with override_settings(POLICY_QUESTION_SET="classic"):
            pc.approve(old, None, 5, classic_answers(), deliver=False)
        self.assertEqual(self._get().json()["set"], b.AI)
        self.assertEqual(self._get(token="expired").json()["set"], b.AI)
        self.assertEqual(self._get(make_org(name="New")).json()["set"], b.AI)
        body = self._get(old).json()
        self.assertEqual((body["set"], body["sections"][0]["title"]), (b.CLASSIC, "Organization Profile"))

    def _preview(self, **body):
        return self.client.post("/api/aup/preview/", body, content_type="application/json")

    def test_preview_takes_either_set(self):
        new = self._preview(use_recommended=True, answers={"0.1": "Acme", "n12.2": ["n12.2.a"]}, fills={"n12.2.a": EMAIL})
        self.assertEqual(new.json()["aup"]["points"][6]["title"], "Red lights")
        old = self._preview(use_recommended=True, answers=AUP_BASE, fills=AUP_FILLS)
        self.assertEqual(old.json()["aup"]["points"][6]["title"], b.bank()["sections"][7]["title"])
        by_key = self._preview(answers={b.SET_KEY: b.CLASSIC, "0.1": "Acme"})
        self.assertIn("5.4", by_key.json()["errors"])
        self.assertIn("n1.1", self._preview(answers={"0.1": "Acme"}).json()["errors"])
        self.assertEqual(self._preview(answers="nonsense").status_code, 400)


class PlainWordsTests(SimpleTestCase):
    def test_no_law_or_legal_wording_in_the_questions(self):
        words = re.compile(r"\b(legal|legally|law|laws|lawful|unlawful|illegal|statutory|legislation|gdpr|hipaa)\b", re.I)
        for question in b.bank(b.AI)["questions"]:
            texts = [question["text"], question["help"], question["template"], question["example"]]
            for opt in question["options"]:
                texts += [opt["text"], opt["note"], opt["wording"], opt["item"], opt["warn"]]
            for text in texts:
                self.assertIsNone(words.search(text or ""), text)
