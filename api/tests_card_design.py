"""The card pictures in the approved prototype's design (card_image.py, card_art.py). The final and hospital policy sets,
the company's own data types and the hospital library belong to other modules, so they are stood in for here."""

import io
import json
from unittest.mock import patch

from django.test import SimpleTestCase
from PIL import Image

from . import card_art, card_image as ci, policy_cards as pc
from .models import Organization
from .plans import library

SCOPE = [("Who must follow this", "Employees and contractors."), ("Where it applies", "Company laptops and phones.")]
LINES = ["Sign in to AI tools with your work account.",
         "Lock your screen when you step away. Never share your AI login. Never paste passwords into AI.",
         "Up to confidential data: Claude for Work.\nPublic data only: DeepL."]


def _open(png) -> Image.Image:
    return Image.open(io.BytesIO(png))


class CardDesignTests(SimpleTestCase):
    def setUp(self):
        self.set_name = "final"
        for target, new in (("api.aup_store.policy_set", lambda org: self.set_name),
                            ("api.aup_store.prohibited_tools", lambda org: set())):
            self._patch(target, new)
        self._patch("api.aup_store.point_count", lambda org: {"final": 13, "hospital": 15}.get(self.set_name, 14))
        self._patch("api.policy_cards.scope", lambda org: SCOPE)

    def _patch(self, target, new):
        p = patch(target, new, create=True)
        p.start()
        self.addCleanup(p.stop)

    def _org(self, lines=LINES, points=15, **kw):
        cards = {str(n): {"title": f"Point {n}", "lines": lines, "version": f"P{n}-A", "number": 1}
                 for n in range(1, points + 1)}
        return Organization(**{"name": "Brightwater", "plan": "basic", "aup_data": json.dumps({"cards": cards}), **kw})

    def _words(self, kind, org) -> str:
        """Everything written on the card."""
        seen, real = [], ci._text
        with patch("api.card_image._text", side_effect=lambda d, x, y, text, *a, **k: (seen.append(text), real(
                d, x, y, text, *a, **k))[1]):
            ci.render(kind, org)
        return "\n".join(seen)

    def test_every_drawing_exists(self):
        icons = {k for k, _p in card_art.WORDS} | set(card_art.TOPIC_ICON.values()) | set(ci.TYPE_MARK.values()) | \
            set(ci.PAW_ICON.values()) | {"wheel", "laptop", "bulb", "target", "eye", "flag"} | \
            {i for t in (ci.TRAFFIC, ci.TRAFFIC_HOSPITAL) for row in t["icons"] for i in row} | \
            {i for c in (ci.SIGNAL_CARD, ci.SIGNAL_CARD_HOSPITAL) for _t, items in c for i, _w in items}
        for name in icons:
            self.assertTrue((card_art.ART / "icon" / f"{name}.png").is_file(), name)
        for name in {*card_art.RULE_SIGNS, *(s for signs in card_art.POINT_SIGNS.values() for s in signs)}:
            self.assertTrue((card_art.ART / "sign" / f"{name}.png").is_file(), name)
        self.assertEqual([len(card_art.POINT_SIGNS[k]) for k in ("final", "hospital")], [13, 15])
        self.assertEqual(len(set(card_art.POINT_SIGNS["hospital"])), 15)          # each point has its own

    def test_the_sign_fits_the_rule(self):
        for text, sign in (("Never share your AI login.", 0), ("Do not use AI to translate.", 0),
                           ("Check facts and names before they go out.", 1), ("AI can be wrong.", 1),
                           ("We look only to protect security.", 2), ("You are protected when you report.", 2),
                           ("Want a new tool? Send a request.", 3), ("Ask legal first.", 3),
                           ("Use only approved AI tools for work.", 4)):
            self.assertEqual(card_art.sign_of(text), sign, text)

    def test_a_mixed_line_is_split_and_no_word_is_lost(self):
        self.assertEqual(card_art.rows_of(LINES[1]), ["Lock your screen when you step away.",
                                                      "Never share your AI login. Never paste passwords into AI."])
        self.assertEqual(card_art.rows_of(LINES[2]), [LINES[2]])                  # the line break stays
        for line in LINES:
            self.assertEqual(" ".join(" ".join(card_art.rows_of(line)).split()), " ".join(line.split()))

    def test_pictures_come_from_the_words(self):
        self.assertEqual(card_art.pick("Never paste a password"), "key")
        self.assertEqual(card_art.pick("Check the medicine dose"), "search")
        self.assertEqual(card_art.pick("Check the medicine dose", hospital=True), "pill")
        self.assertEqual(card_art.pick("zzz", (), "lock"), "lock")
        self.assertEqual(card_art.pick("zzz", ("lock",), "lock"), "bulb")         # not the same picture twice

    def test_policy_card_shows_the_approved_words_the_legend_and_the_scope(self):
        words = self._words("aup-4", self._org())
        for text in ("Brightwater AI policy, point 4 of 13", "Point 4", LINES[0], LINES[2], "Never do this", "Do this",
                     "Never share your AI login. Never paste passwords into AI.", *SCOPE[0], *SCOPE[1]):
            self.assertIn(text, words)
        self.assertNotIn("Check first", words)                                    # only the signs on this card

    def test_trial_policy_card_has_no_company_name(self):
        self.assertNotIn("Brightwater", self._words("aup-4", self._org(plan="trial")))

    def test_all_points_of_both_sets_draw(self):
        for self.set_name, total in (("final", 13), ("hospital", 15)):
            org = self._org(sector="hospital" if total == 15 else "company")
            for n in range(1, total + 1):
                self.assertTrue(ci.valid_kind(f"aup-{n}"))
                self.assertEqual(_open(ci.render(f"aup-{n}", org)).width, (ci.W + ci.SHADOW + 2) * ci.S)
        self.assertFalse(ci.valid_kind("aup-16"))

    def test_the_older_sets_keep_their_design(self):
        self.set_name = "classic"
        with patch("api.card_image._point_card") as new, patch("api.card_image._rail", wraps=ci._rail) as rail:
            ci.render("aup-5", self._org(points=14))
        new.assert_not_called()
        rail.assert_called()

    def test_no_approved_card_yet(self):
        self.assertIn("still being set up", self._words("aup-1", self._org(aup_data="")))

    def test_long_words_and_many_rules_are_not_cut_off(self):
        d = ci.ImageDraw.Draw(Image.new("RGB", (4, 4)))
        for row in ci._wrap(d, "Write to a_very_long_name_without_breaks@brightwater.example today", "medium", 18.5, 180):
            self.assertLessEqual(d.textlength(" ".join(w for w, _k in row), font=ci._font("medium", 18.5)), 180 * ci.S)
        short, long = (_open(ci.render("aup-2", self._org(lines=LINES * n))).height for n in (1, 12))
        self.assertGreater(long, short + 11 * 3 * 60 * ci.S)

    def test_traffic_light_shows_the_companys_own_data_types(self):
        org = self._org()
        plain, before = self._words("traffic_light", org), ci.version_for("traffic_light", org)
        self.assertIn("Health or biometric data", plain)
        self.assertIn("Red: stop", plain)
        with patch("api.card_image._own_lights", return_value={"r": ["Merger plans"], "a": [], "g": ["Brochures"]}):
            words = self._words("traffic_light", org)
            self.assertNotEqual(ci.version_for("traffic_light", org), before)     # Slack fetches the new picture
        self.assertIn("Merger plans", words)
        self.assertIn("Brochures", words)
        with patch("api.card_image._own_lights", return_value={"r": [], "a": [], "g": []}):
            self.assertEqual(ci.version_for("traffic_light", org), before)

    def test_hospital_words(self):
        org = self._org(sector="hospital")
        self.assertIn("Someone could be identified or harmed.", self._words("traffic_light", org))
        self.assertIn("Keep patients private", self._words("highway_code", org))
        for kind in ci.KINDS:
            self.assertNotEqual(ci.version_for(kind, org), ci.version_for(kind, self._org()))

    def test_awareness_card_keeps_every_sentence(self):
        for card in library()[1:120:7]:
            words = " ".join(self._words(f"pkg-{card['no']}", self._org()).split())
            for sentence in card_art.sentences(ci._plain(card["message"])):
                self.assertIn(sentence, words, card["no"])
            self.assertIn(ci._plain(card["hook"]), words)

    def test_hospital_awareness_card(self):
        card = {"no": "H019", "title": "Handover Notes", "type": "Checklist", "code": "H05", "hook": "Read it first.",
                "message": "Check the medicine dose. Tell the patient.", "action": "Do this: read one note aloud."}
        with patch("api.plans.card_by_no", return_value=card), \
                patch("api.card_art.picture", wraps=card_art.picture) as picture:
            words = self._words("pkg-H019", self._org())
        self.assertIn(("scene", "ambulance"), [c.args[:2] for c in picture.call_args_list])
        self.assertIn("Do this: read one note aloud.", words)
        self.assertNotIn("Do this: Do this", words)

    def test_the_signal_card_uses_its_own_words(self):
        words = self._words("pkg-001", self._org())
        self.assertIn("Amber: proceed, with a check", words)
        self.assertIn("three-second check", words)

    def test_who_and_where_change_the_link(self):
        org = self._org()
        before = ci.version_for("aup-1", org)
        with patch("api.policy_cards.scope", return_value=[("Who must follow this", "Everyone.")]):
            self.assertNotEqual(ci.version_for("aup-1", org), before)

    def test_a_tool_marked_prohibited_changes_the_link(self):
        org = self._org()
        before = ci.version_for("aup-6", org)
        with patch("api.policy_cards.visible_lines", side_effect=lambda _org, lines: lines[:2]):
            self.assertNotEqual(ci.version_for("aup-6", org), before)

    def test_alt_text_is_unchanged(self):
        self.assertEqual(ci.alt_text("traffic_light"), "Traffic Light Check")
        self.assertEqual(ci.alt_text("aup-4", self._org()), f"Policy card · {pc.short(self._org(), 4)}")
