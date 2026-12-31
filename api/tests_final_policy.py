"""The final (company, 13 points) and hospital (15 points) policy questions: their words against the prototype's own
line(), which set an organization gets, what each card needs, approving them all, versions and uploads."""

import json
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from . import aup_builder as b, aup_store, aup_upload, licensing, policy_cards as pc
from .management.commands.import_policy_points import CASES, SETS, our_answers
from .models import AIDLUser, AupUpload, RegisteredApp
from .tests import make_org, make_user
from .tests_trial import trial_org

TOM = "Tom Becker, tom@brightwater.example"


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


class PrototypeWordsTests(SimpleTestCase):
    """policy_points_cases.json holds what the prototype itself said, for the recommended answers and every other
    option (import_policy_points)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.saved = json.loads(CASES.read_text(encoding="utf-8"))

    def _compare(self, name, a, x, want):
        prefix = SETS[name][0]
        base = {**b.recommended_answers(name), f"{prefix}.tools": {}}
        answers, fills, _tools = our_answers(name, a, x, base)
        shown = b.visible_questions(answers)
        self.assertEqual({q["id"][2:]: b.point_line(q, answers, fills) for q in shown}, want["lines"], (a, x))
        self.assertEqual([q["id"][2:] for q in shown if b.warning(q, answers, fills)], want["gaps"], (a, x))
        self.assertEqual(b.conflicts(answers), want["warn"], (a, x))
        changed = [o.split(":")[0] for o in want["own"] if o.split(":")[0] not in ("contact", "owner", "tools")]
        self.assertEqual([q["id"][2:] for q in shown if q["type"] in ("single", "multi")
                          and not b.is_recommended(q, answers)], changed, (a, x))
        # the card's own lines are the same sentences in the same order
        for n in range(1, aup_store.count_in(name) + 1):
            card = [want["lines"][q["id"][2:]] for q in shown if q["section"] == n]
            tools = list(answers[f"{prefix}.tools"])
            self.assertEqual("\n".join(pc.lines(n, {"answers": answers, "fills": fills, "tools": tools})),
                             "\n".join(t for t in card if t), (n, a, x))

    def test_every_answer_reads_as_in_the_prototype(self):
        for name in SETS:
            saved = self.saved[name]
            full = saved["recommended"]
            self._compare(name, {}, {}, full)
            self.assertGreater(len(saved["cases"]), 450)
            for c in saved["cases"]:
                lines = {k: v for k, v in full["lines"].items() if k not in c["hidden"]}
                self._compare(name, c["a"], c["x"], {**c, "lines": {**lines, **c["lines"]}})

    def test_every_option_was_compared(self):
        for name, (prefix, _source) in SETS.items():
            seen = set()
            for c in self.saved[name]["cases"]:
                for value in our_answers(name, c["a"], c["x"], {})[0].values():
                    seen |= set(value if isinstance(value, list) else [value] if isinstance(value, str) else [])
            options = {o["id"] for q in b.bank(name)["questions"] for o in q["options"]}
            self.assertEqual(options - seen, set())
            self.assertTrue(all(o.startswith(f"{prefix}.") for o in options))

    def test_rows_and_signs(self):
        for name in SETS:
            for text, rows, signs in self.saved[name]["rows"]:
                self.assertEqual(pc.rows_of(text), rows)
                self.assertEqual([pc.sign_of(t) for t in rows], signs, rows)

    def test_the_banks(self):
        self.assertEqual([aup_store.count_in(n) for n in (b.FINAL, b.HOSPITAL, b.AI, b.CLASSIC)], [13, 15, 14, 14])
        for name in SETS:
            bank = b.bank(name)
            self.assertTrue(all(s["title"] and s["icon"] and s["layout"] for s in bank["sections"]))
            for q in bank["questions"]:
                self.assertEqual(b.question(q["id"]), q)
                self.assertTrue(all(len(o["text"]) <= 75 for o in q["options"]), q["id"])  # Slack's limit
                self.assertTrue(q["type"] == "tools" or len(q["help"]) <= 150, q["id"])


class WhoTests(SimpleTestCase):
    def test_name_and_email(self):
        for typed, parts in ((TOM, ("Tom Becker", "tom@brightwater.example")), ("", ("", "")), (None, ("", "")),
                             ("Tom Becker", ("Tom Becker", "")), ("tom@x.example", ("", "tom@x.example")),
                             ("Tom Becker <tom@x.example>", ("Tom Becker", "tom@x.example")),
                             ("Becker, Tom tom@x.example", ("Becker, Tom", "tom@x.example"))):
            self.assertEqual(b.who_parts(typed), parts)
        self.assertEqual(b.who_value(" Tom Becker ", "tom@brightwater.example"), TOM)
        self.assertEqual(b.who_value("", ""), "")

    def test_a_half_typed_person_is_a_problem(self):
        a = {"answers": {**b.recommended_answers(b.FINAL), "f.contact": "Tom Becker"}, "fills": {}, "tools": []}
        self.assertEqual(pc.problems(8, a), {"f.contact": "Enter a name and a full email address."})
        a["answers"]["f.contact"] = TOM
        self.assertEqual(pc.problems(8, a), {})
        self.assertIn(f"AI problem? Tell {TOM}.", pc.lines(8, a))

    def test_unfinished_choices(self):
        a = {"answers": {**b.recommended_answers(b.FINAL), "f.pers": "f.pers.x", "f.acc": ""}, "fills": {}, "tools": []}
        self.assertEqual(pc.problems(2, a), {"f.pers": "Please fill in: Exact words for the card.",
                                             "f.acc": "Please answer this question."})


class WhichSetTests(TestCase):
    def test_new_organizations(self):
        company, hospital = make_org(plan="basic"), make_org(plan="basic", sector="hospital")
        school = make_org(plan="basic", sector="school")
        self.assertEqual([aup_store.policy_set(o) for o in (None, company, hospital, school)],
                         [b.FINAL, b.FINAL, b.HOSPITAL, b.SCHOOL])
        self.assertEqual([aup_store.point_count(o) for o in (company, hospital, school)], [13, 15, 16])
        self.assertEqual([pc.free_topics(o) for o in (company, hospital, school)], [(4, 7), (4, 5), (5, 8)])
        self.assertEqual(pc.topics(hospital), list(range(1, 16)))
        self.assertEqual((pc.short(company, 13), pc.short(company, 14), pc.icon(company, 14)),
                         ("Agree & keep up to date", "", "📌"))
        self.assertEqual(pc.short(hospital, 4), "Clinical decisions stay human")
        aup_store.save_company(company, ["India"], "Education")
        self.assertEqual(aup_store.policy_set(company), b.AI)

    def test_the_older_sets_can_still_be_chosen(self):
        org = make_org()
        for name in (b.AI, b.CLASSIC):
            with override_settings(POLICY_QUESTION_SET=name):
                self.assertEqual(aup_store.policy_set(org), name)

    def test_google_and_moodle_organizations_keep_the_ai_topics(self):
        from integrations.google_workspace.models import WorkspaceMember

        org = make_org()
        WorkspaceMember.objects.create(organization_id=str(org.pk))
        self.assertEqual(aup_store.policy_set(org), b.AI)
        org.slack_team_id = "T1"
        self.assertEqual(aup_store.policy_set(org), b.FINAL)

    def test_approved_cards_keep_their_set_and_versions(self):
        for name in (b.AI, b.CLASSIC):
            org = make_org(plan="basic")
            with override_settings(POLICY_QUESTION_SET=name):
                a = {**aup_store.answers(org, with_tools=False), "tools": ["Claude"]}
                topic = 3 if name == b.AI else 7
                for n in (5, 8, topic):
                    pc.approve(org, None, n, a, deliver=False)
            before = {n: (c["version"], c["lines"]) for n, c in aup_store.cards(org).items()}
            org.refresh_from_db()
            self.assertEqual((aup_store.policy_set(org), pc.scope(org), pc.needs(org)), (name, [], []))
            self.assertEqual(pc.state(org, 5), "sent")
            self.assertEqual(pc.approved_tools(org), {"Claude": "Approved"})
            pc.approve(org, None, 5, aup_store.answers(org), deliver=False)
            self.assertEqual({n: (c["version"], c["lines"]) for n, c in aup_store.cards(org).items()}, before)

    def test_the_trial_includes_two_points(self):
        org = trial_org()
        self.assertEqual(pc.available(org), [4, 7])
        self.assertEqual(pc.ordered(org), [4, 7, 1, 2, 3, 5, 6, 8, 9, 10, 11, 12, 13])
        self.assertEqual(pc.trial_summary(org), {"free": 2, "paid": 11,
                                                 "names": ["Passwords & sign-in", "Email, chat & social media"]})
        self.assertEqual(pc.approve_recommended(org, None), [4, 7])
        self.assertEqual(pc.needs(org), [])


class PolicyScreenTests(TestCase):
    def setUp(self):
        self.org = make_org(name="Brightwater Logistics", plan="basic", slack_team_id="T77")
        self.member = make_user(self.org, role=AIDLUser.Role.LEARNER)

    def _save(self, tools=None, **answers):
        a = aup_store.answers(self.org)
        a["answers"].update({k.replace("_", "."): v for k, v in answers.items()})
        aup_store.save_answers(self.org, a["answers"], a["fills"], a["tools"] if tools is None else tools)
        self.org.refresh_from_db()

    def _ready(self):
        self._save(["DeepL", "Claude for Work"], f_contact=TOM, f_tools={"Claude for Work": "conf"})

    def test_everything_starts_on_the_recommendation(self):
        a = pc.ensure_answers(self.org)
        saved = json.loads(self.org.aup_data)["answers"]
        self.assertEqual((saved["f.see"], saved["f.cred"]), ("f.see.c", ["f.cred.a", "f.cred.b", "f.cred.c", "f.cred.d"]))
        self._save(f_see="f.see.b")
        pc.ensure_answers(self.org)
        self.assertEqual(aup_store.answers(self.org)["answers"]["f.see"], "f.see.b")  # the admin's answer stays
        for n in pc.topics(self.org):
            self.assertTrue(all(r["tag"] in ("rec", "need", "add") for r in pc.rules(self.org, n, a)), n)
            self.assertTrue(pc.lines(n, a))

    def test_needs_on_paid_plans(self):
        self.assertEqual(pc.needs(self.org), [
            {"id": "contact", "topic": 8, "text": "Name who handles AI problems", "button": "Add a name"},
            {"id": "tools", "topic": 6, "text": "List your approved AI tools", "button": "Add your tools"}])
        a = aup_store.answers(self.org)
        self.assertEqual(pc.problems(6, a), {})
        self.assertEqual(pc.problems(6, a, self.org), {"tools": "List your approved AI tools."})
        self.assertEqual(pc.problems(8, a, self.org), {"f.contact": "Name who handles AI problems."})
        self._save(f_pos="f.pos.c")  # no approved list yet: nothing to list
        self.assertEqual([x["id"] for x in pc.needs(self.org)], ["contact"])
        self._ready()
        self.assertEqual(pc.needs(self.org), [])
        self.org.plan = "trial"
        self.org.save(update_fields=["plan"])
        self._save([], f_contact="")
        self.assertEqual(pc.needs(self.org), [])

    def test_rules(self):
        rows = {r["id"]: r for r in pc.rules(self.org, 6)}
        self.assertEqual(list(rows), ["f.pos", "f.tools", "f.new", "f.out", "f.agent"])
        self.assertEqual((rows["f.pos"]["tag"], rows["f.pos"]["note"], rows["f.pos"]["button"]), ("rec", "", "Change"))
        self.assertEqual((rows["f.tools"]["tag"], rows["f.tools"]["button"], rows["f.tools"]["line"]),
                         ("need", "Add your tools", "Ask your AIDL admin which AI tools are approved."))
        self.assertEqual(rows["f.tools"]["note"], "A paid programme needs this before it can start.")
        owner = pc.rules(self.org, 13)[-1]
        self.assertEqual((owner["tag"], owner["note"]), ("add", "Naming a person helps your team know who to contact."))
        self._save(f_agent="f.agent.c")
        row = pc.rules(self.org, 6)[-1]
        self.assertEqual((row["tag"], row["note"][:28]), ("own", "The AI AUP asks for a named "))
        self.assertNotIn("f.tools", [q["id"] for q in pc.questions(6, aup_store.answers(self.org)["answers"])])

    def test_approve_all_recommended(self):
        done = pc.approve_recommended(self.org, None)
        self.assertEqual(done, [n for n in range(1, 14) if n not in (6, 8)])  # those two need the admin
        self.assertEqual([pc.state(self.org, n) for n in (1, 6)], ["sent", "new"])
        self.assertEqual(pc.approve_recommended(self.org, None), [])
        self._ready()
        self.assertEqual(pc.approve_recommended(self.org, None), [6, 8])
        self._save(f_pers="f.pers.a")
        self.assertEqual(pc.state(self.org, 2), "edited")
        self.assertEqual(pc.approve_recommended(self.org, None), [])  # an edited card is sent again only when asked
        self.assertEqual(pc.approve_recommended(self.org, None, [2, 3]), [2])
        self.assertEqual(aup_store.card(self.org, 2)["number"], 2)

    def test_delivered_together_once_started(self):
        with patch("api.admin_setup.started", return_value=True), patch.object(pc, "deliver_cards") as send:
            done = pc.approve_recommended(self.org, None)
        send.assert_called_once_with(self.org.pk, done)

    def test_contact_and_tools_come_from_the_approved_cards(self):
        self.assertIsNone(pc.contact(self.org))
        self.assertIsNone(pc.approved_tools(self.org))
        self._ready()
        self.assertIsNone(pc.contact(self.org))
        pc.approve_recommended(self.org, None)
        self.assertEqual(pc.contact(self.org), {"name": "Tom Becker", "email": "tom@brightwater.example"})
        want = {"DeepL": "Public data only", "Claude for Work": "Up to confidential data"}
        self.assertEqual(pc.approved_tools(self.org), want)
        self.assertEqual(aup_store.card(self.org, 6)["lines"][1:3],
                         ["Up to confidential data: Claude for Work.", "Public data only: DeepL."])
        self._save(["DeepL"])  # not approved yet: people still see the approved list
        self.assertEqual(pc.approved_tools(self.org), want)
        self.assertEqual(pc.state(self.org, 6), "edited")

    def test_no_list_and_no_limits(self):
        self._ready()
        self._save(f_data="f.data.c")
        pc.approve_recommended(self.org, None, [6])
        self.assertEqual(pc.approved_tools(self.org), {"DeepL": "Approved", "Claude for Work": "Approved"})
        self.assertIn("Approved AI tools: DeepL and Claude for Work.", aup_store.card(self.org, 6)["lines"])
        self._save(f_pos="f.pos.c")
        pc.approve_recommended(self.org, None, [6])
        self.assertIsNone(pc.approved_tools(self.org))

    def test_a_prohibited_tool_leaves_the_card(self):
        self._save(["Research and Drafts", "DeepL", "Claude"], f_contact=TOM, f_tools={"Claude": "int"})
        pc.approve_recommended(self.org, None)
        lines = aup_store.card(self.org, 6)["lines"]
        for name, second in (("DeepL", ["Up to internal data: Claude.", "Public data only: Research and Drafts."]),
                             ("Claude", ["Public data only: Research and Drafts."]),
                             ("Research and Drafts", ["Ask your AIDL admin which AI tools are approved."])):
            RegisteredApp.objects.create(organization_id=str(self.org.pk), name=name, is_active=True,
                                         status=RegisteredApp.Status.REJECTED)
            self.assertEqual(pc.visible_lines(self.org, lines), [lines[0], *second, *lines[3:]])
            self.assertEqual(pc.state(self.org, 6), "sent")
        self.assertEqual(pc.approved_tools(self.org), {})

    def test_changed_lines(self):
        pc.approve_recommended(self.org, None)
        self.assertEqual(pc.changed_lines(self.org, self.member, 4), [])  # never agreed
        licensing.acknowledge(self.member, "aup_4", aup_store.card_version(self.org, 4))
        self.assertEqual(pc.changed_lines(self.org, self.member, 4), [])
        self._save(f_sign="f.sign.b")
        pc.approve_recommended(self.org, None, [4])
        want = ["Sign in to AI tools with your work account and a second step, such as a code on your phone."]
        self.assertEqual(pc.changed_lines(self.org, self.member, 4), want)
        self._save(f_cred=["f.cred.a", "f.cred.d"])  # a third version: still compared with the one they agreed to
        pc.approve_recommended(self.org, None, [4])
        self.assertEqual(pc.changed_lines(self.org, self.member, 4),
                         [*want, "Never paste passwords, keys or codes into AI."])
        licensing.acknowledge(self.member, "aup_4", aup_store.card_version(self.org, 4))
        self.assertEqual(pc.changed_lines(self.org, self.member, 4), [])

    def test_scope(self):
        self.assertEqual([h for h, _ in pc.scope(self.org)], ["Who must follow this", "Where it applies"])
        self.assertIn("Company laptops", pc.scope(self.org)[1][1])
        self.assertIn("Hospital computers", pc.scope(make_org(sector="hospital"))[1][1])

    def test_answers_that_do_not_fit_together(self):
        self._save(f_data="f.data.c", f_pos="f.pos.b")
        a = aup_store.answers(self.org)
        self.assertEqual((len(pc.warnings(5, a)), pc.warnings(6, a)), (1, []))

    def test_no_such_point(self):
        with self.assertRaises(ValueError):
            pc.approve(self.org, None, 14, aup_store.answers(self.org), deliver=False)

    def test_point_15_counts(self):
        org = make_org(plan="basic", sector="hospital")
        pc.approve_recommended(org, None)
        self.assertIn(15, aup_store.required_points(org))
        for n, version in aup_store.required_points(org).items():
            licensing.acknowledge(self.member, aup_store.point_item(n), version)
        self.assertTrue(aup_store.all_points_accepted(self.member, org))


class ApiAndUploadTests(TestCase):
    def test_questions_and_preview(self):
        body = self.client.get("/api/aup/questions/").json()
        self.assertEqual((body["set"], len(body["sections"])), (b.FINAL, 13))
        out = self.client.post("/api/aup/preview/", {"use_recommended": True, "answers": {"h.contact": TOM}},
                               content_type="application/json").json()
        self.assertEqual(len(out["aup"]["points"]), 15)
        self.assertIn(f"AI problem? Tell {TOM}.", out["text"])

    def test_an_upload_writes_a_card_for_every_point(self):
        for sector, count in (("company", 13), ("hospital", 15)):
            org = make_org(plan="enterprise", sector=sector)
            answer = json.dumps({"cards": [{"no": n, "covered": True, "headline": "h", "summary": "Be careful.", "do": [],
                                            "dont": [], "source_quote": ""} for n in range(1, 16)]})
            up = AupUpload.objects.create(organization_id=str(org.pk), organization_name=org.name, file_name="p.txt",
                                          file_type="txt", file_size=1, text="x", status=AupUpload.Status.READY)
            with patch("api.aup_upload.openai_ai.chat", return_value=answer) as chat:
                cards = aup_upload.generate(up)
            self.assertIn(f"({count} cards, numbered as shown)", chat.call_args.args[0][1]["content"])
            self.assertIn("How must staff sign in to AI tools?", chat.call_args.args[0][1]["content"])
            self.assertEqual((len(cards), aup_upload.cards_set(cards)), (count, aup_store.policy_set(org)))
            up.cards = _dump(cards)
            aup_upload.publish(org, up, None)
            org.refresh_from_db()
            self.assertEqual(sorted(aup_store.cards(org)), list(range(1, count + 1)))
            self.assertEqual((pc.needs(org), pc.state(org, 1), pc.approved_tools(org)), ([], "sent", None))
            up.cards = _dump(cards[:-1])
            with self.assertRaises(aup_upload.UploadError):
                aup_upload.publish(org, up, None)
