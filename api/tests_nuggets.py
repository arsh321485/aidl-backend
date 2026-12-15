"""Tests for the Nuggets feature (nuggets.py, card_image.py nugget drawer, model, settings)."""

from datetime import datetime, time, timedelta, timezone as dt_tz
from io import BytesIO
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import card_image, licensing, nuggets
from .models import AIDLUser, NuggetDelivery, Organization
from .tests import _accept_aup, _answer_policy, _approve_all, make_org, make_user
from .tests_trial import Slack, licensed, trial_org


def _noon_utc(offset_days=0):
    base = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
    return base + timedelta(days=offset_days)


def _next_weekday(dt):
    while dt.weekday() >= 5:
        dt += timedelta(days=1)
    return dt


class SeriesContentTests(TestCase):
    """The series() function returns the right number and shape of nuggets for each card type."""

    def setUp(self):
        self.org = trial_org()
        _answer_policy(self.org)
        self.org.refresh_from_db()

    def test_traffic_light_has_three_nuggets(self):
        items = nuggets.series(self.org, "traffic_light")
        self.assertEqual(len(items), 3)
        titles = [n["title"] for n in items]
        self.assertIn("Red light", titles)
        self.assertIn("Amber light", titles)
        self.assertIn("Green light", titles)

    def test_highway_code_has_five_nuggets(self):
        items = nuggets.series(self.org, "highway_code")
        self.assertEqual(len(items), 5)
        for n in items:
            self.assertEqual(n["shape"], "onboarding")
            self.assertEqual(n["badge"], "2")

    def test_policy_card_gives_one_nugget_per_rule(self):
        items = nuggets.series(self.org, "aup_5")
        self.assertGreater(len(items), 0)
        self.assertLessEqual(len(items), nuggets.MAX_PER_CARD)
        for n in items:
            self.assertEqual(n["shape"], "policy")

    def test_awareness_card_returns_nothing(self):
        items = nuggets.series(self.org, "pkg-1")
        self.assertEqual(items, [])

    def test_unknown_source_returns_nothing(self):
        self.assertEqual(nuggets.series(self.org, "banana"), [])

    def test_series_items_have_key_and_index(self):
        items = nuggets.series(self.org, "traffic_light")
        for i, n in enumerate(items, 1):
            self.assertEqual(n["idx"], i)
            self.assertEqual(n["of"], 3)
            self.assertEqual(n["key"], f"traffic_light:{i}")
            self.assertEqual(n["source"], "traffic_light")

    def test_get_returns_one_nugget(self):
        n = nuggets.get(self.org, "traffic_light", 2)
        self.assertIsNotNone(n)
        self.assertEqual(n["idx"], 2)

    def test_get_out_of_range(self):
        self.assertIsNone(nuggets.get(self.org, "traffic_light", 0))
        self.assertIsNone(nuggets.get(self.org, "traffic_light", 99))


class KindParsingTests(TestCase):
    def test_valid_onboarding_kinds(self):
        self.assertTrue(nuggets.valid_kind("nug-traffic_light-1"))
        self.assertTrue(nuggets.valid_kind("nug-highway_code-3"))

    def test_valid_policy_kind(self):
        self.assertTrue(nuggets.valid_kind("nug-aup_5-2"))

    def test_invalid_kinds(self):
        self.assertFalse(nuggets.valid_kind("nug-banana-1"))
        self.assertFalse(nuggets.valid_kind("traffic_light"))
        self.assertFalse(nuggets.valid_kind("nug-traffic_light-"))
        self.assertFalse(nuggets.valid_kind("nug--1"))

    def test_parse_round_trip(self):
        source, idx = nuggets.parse_kind("nug-traffic_light-2")
        self.assertEqual(source, "traffic_light")
        self.assertEqual(idx, 2)
        self.assertEqual(nuggets.kind_for(source, idx), "nug-traffic_light-2")


@override_settings(NUGGETS_ENABLED=True, NUGGETS_ON_TRIAL=True, AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class QueueingTests(TestCase):
    """on_acknowledged queues nuggets only when rules are met."""

    def setUp(self):
        self.org = trial_org()
        _answer_policy(self.org)
        self.org.refresh_from_db()
        self.learner = licensed(self.org, "U2")

    def test_acknowledge_queues_nuggets(self):
        count = nuggets.on_acknowledged(self.learner, "traffic_light", "v1")
        self.assertEqual(count, 3)
        self.assertEqual(NuggetDelivery.objects.filter(user_id=str(self.learner.pk), source="traffic_light").count(), 3)

    def test_idempotent(self):
        nuggets.on_acknowledged(self.learner, "traffic_light", "v1")
        count = nuggets.on_acknowledged(self.learner, "traffic_light", "v1")
        self.assertEqual(count, 0)
        self.assertEqual(NuggetDelivery.objects.filter(user_id=str(self.learner.pk)).count(), 3)

    def test_admins_get_no_nuggets(self):
        admin = make_user(self.org, role=AIDLUser.Role.ADMIN, microsoft_id="slack:T9:U99")
        count = nuggets.on_acknowledged(admin, "traffic_light", "v1")
        self.assertEqual(count, 0)

    @override_settings(NUGGETS_ENABLED=False)
    def test_disabled_means_no_queueing(self):
        self.assertEqual(nuggets.on_acknowledged(self.learner, "traffic_light", "v1"), 0)

    @override_settings(NUGGETS_ON_TRIAL=False)
    def test_trial_switch_blocks_trial_orgs(self):
        self.assertEqual(nuggets.on_acknowledged(self.learner, "traffic_light", "v1"), 0)

    def test_new_version_cancels_old_pending(self):
        nuggets.on_acknowledged(self.learner, "aup_5", "P5-aaa")
        old_count = NuggetDelivery.objects.filter(user_id=str(self.learner.pk), version="P5-aaa",
                                                  status=NuggetDelivery.Status.PENDING).count()
        self.assertGreater(old_count, 0)
        nuggets.on_acknowledged(self.learner, "aup_5", "P5-bbb")
        self.assertEqual(NuggetDelivery.objects.filter(user_id=str(self.learner.pk), version="P5-aaa",
                                                       status=NuggetDelivery.Status.PENDING).count(), 0)
        self.assertEqual(NuggetDelivery.objects.filter(user_id=str(self.learner.pk), version="P5-aaa",
                                                       status=NuggetDelivery.Status.CANCELLED).count(), old_count)

    def test_awareness_cards_produce_no_nuggets(self):
        self.assertEqual(nuggets.on_acknowledged(self.learner, "pkg-1", "v1"), 0)

    def test_not_before_dates_are_working_days(self):
        nuggets.on_acknowledged(self.learner, "traffic_light", "v1")
        rows = list(NuggetDelivery.objects.filter(user_id=str(self.learner.pk)).order_by("idx"))
        for row in rows:
            self.assertLess(row.not_before.weekday(), 5, f"idx {row.idx} scheduled on a weekend")


@override_settings(NUGGETS_ENABLED=True, NUGGETS_ON_TRIAL=True, NUGGETS_PER_DAY=2,
                   AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class DispatchTests(TestCase):
    """dispatch() sends the right nuggets at the right times."""

    def setUp(self):
        self.org = trial_org()
        _answer_policy(self.org)
        self.org.refresh_from_db()
        self.learner = licensed(self.org, "U2")
        self.slack = Slack()

    def _queue_tl(self, version="v1"):
        nuggets.on_acknowledged(self.learner, "traffic_light", version)
        NuggetDelivery.objects.filter(user_id=str(self.learner.pk), source="traffic_light").update(
            not_before=timezone.now() - timedelta(hours=1))

    def test_sends_up_to_max_per_day(self):
        self._queue_tl()
        now = _noon_utc()
        now = _next_weekday(now)
        NuggetDelivery.objects.filter(user_id=str(self.learner.pk), source="traffic_light").update(
            not_before=now - timedelta(hours=1))
        with patch("api.slack_client.slack_api", self.slack):
            sent = nuggets.dispatch(self.org, now)
        self.assertLessEqual(sent, 2)
        self.assertGreater(sent, 0)

    def test_nothing_on_weekends(self):
        self._queue_tl()
        sat = _noon_utc()
        while sat.weekday() != 5:
            sat += timedelta(days=1)
        with patch("api.slack_client.slack_api", self.slack):
            sent = nuggets.dispatch(self.org, sat)
        self.assertEqual(sent, 0)

    def test_nothing_outside_hours(self):
        self._queue_tl()
        weekday = _next_weekday(_noon_utc())
        late = weekday.replace(hour=22)
        with patch("api.slack_client.slack_api", self.slack):
            sent = nuggets.dispatch(self.org, late)
        self.assertEqual(sent, 0)

    def test_left_learner_nuggets_cancelled(self):
        self._queue_tl()
        self.learner.slack_left_at = timezone.now()
        self.learner.save(update_fields=["slack_left_at"])
        now = _next_weekday(_noon_utc())
        NuggetDelivery.objects.filter(user_id=str(self.learner.pk), source="traffic_light").update(
            not_before=now - timedelta(hours=1))
        with patch("api.slack_client.slack_api", self.slack):
            nuggets.dispatch(self.org, now)
        self.assertEqual(NuggetDelivery.objects.filter(user_id=str(self.learner.pk),
                                                       status=NuggetDelivery.Status.PENDING).count(), 0)

    def test_expired_nuggets_cleaned_up(self):
        self._queue_tl()
        now = _next_weekday(_noon_utc())
        NuggetDelivery.objects.filter(user_id=str(self.learner.pk)).update(
            not_before=now - timedelta(days=nuggets.EXPIRE_DAYS + 1))
        with patch("api.slack_client.slack_api", self.slack):
            nuggets.dispatch(self.org, now)
        self.assertEqual(NuggetDelivery.objects.filter(user_id=str(self.learner.pk),
                                                       status=NuggetDelivery.Status.PENDING).count(), 0)

    @override_settings(NUGGETS_ENABLED=False)
    def test_dispatch_disabled(self):
        self._queue_tl()
        with patch("api.slack_client.slack_api", self.slack):
            self.assertEqual(nuggets.dispatch(self.org), 0)


@override_settings(NUGGETS_ENABLED=True, NUGGETS_ON_TRIAL=True,
                   AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class TeamsDispatchTests(TestCase):
    """Teams nuggets use the bot and handle no_chat."""

    def setUp(self):
        self.org = make_org(name="Contoso", ms_tenant_id="t1", teams_team_id="team1", plan="trial")
        self.learner = make_user(self.org, role=AIDLUser.Role.LEARNER, microsoft_id="aad:uid1", full_name="Taylor")
        self.learner.licence_issued = True
        self.learner.licence_number = "AIDL-0001-0001"
        self.learner.licence_issued_at = timezone.now() - timedelta(days=1)
        self.learner.licence_expires_at = timezone.now() + timedelta(days=300)
        self.learner.save()

    def test_teams_no_chat_waits(self):
        nuggets.on_acknowledged(self.learner, "traffic_light", "v1")
        now = _next_weekday(_noon_utc())
        NuggetDelivery.objects.filter(user_id=str(self.learner.pk)).update(
            not_before=now - timedelta(hours=1))
        with patch("api.nuggets._send_teams", return_value="wait"):
            sent = nuggets.dispatch(self.org, now)
        self.assertEqual(sent, 0)
        self.assertEqual(NuggetDelivery.objects.filter(user_id=str(self.learner.pk),
                                                       status=NuggetDelivery.Status.PENDING).count(), 3)

    def test_teams_blocked_drops(self):
        nuggets.on_acknowledged(self.learner, "traffic_light", "v1")
        now = _next_weekday(_noon_utc())
        NuggetDelivery.objects.filter(user_id=str(self.learner.pk)).update(
            not_before=now - timedelta(hours=1))
        with patch("api.nuggets._send_teams", return_value="drop"):
            nuggets.dispatch(self.org, now)
        cancelled = NuggetDelivery.objects.filter(user_id=str(self.learner.pk),
                                                   status=NuggetDelivery.Status.CANCELLED).count()
        self.assertGreater(cancelled, 0)


@override_settings(NUGGETS_ENABLED=True, NUGGETS_ON_TRIAL=True,
                   AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class AcknowledgeHookTests(TestCase):
    """licensing.acknowledge calls nuggets.on_acknowledged."""

    def setUp(self):
        self.org = trial_org()
        _approve_all(self.org)
        _answer_policy(self.org)
        self.org.refresh_from_db()
        self.learner = licensed(self.org, "U2")

    def test_acknowledge_triggers_nugget_queueing(self):
        with patch("api.slack_client.slack_api", Slack()):
            licensing.acknowledge(self.learner, "traffic_light")
        self.assertGreater(NuggetDelivery.objects.filter(user_id=str(self.learner.pk), source="traffic_light").count(), 0)


@override_settings(AUTH_EMAIL_OTP=False, AUTH_CAPTCHA=False)
class CardImageTests(TestCase):
    """card_image accepts nugget kinds and renders without crashing."""

    def setUp(self):
        self.org = trial_org()
        _answer_policy(self.org)
        self.org.refresh_from_db()

    def test_valid_kind_accepts_nuggets(self):
        self.assertTrue(card_image.valid_kind("nug-traffic_light-1"))
        self.assertTrue(card_image.valid_kind("nug-highway_code-2"))
        self.assertTrue(card_image.valid_kind("nug-aup_5-1"))

    def test_render_traffic_light_nugget(self):
        img = card_image.png_for("nug-traffic_light-1", self.org)
        self.assertIsInstance(img, bytes)
        self.assertGreater(len(img), 100)
        from PIL import Image
        im = Image.open(BytesIO(img))
        self.assertEqual(im.format, "PNG")
        self.assertGreater(im.height, 200)

    def test_render_highway_code_nugget(self):
        img = card_image.png_for("nug-highway_code-1", self.org)
        self.assertIsInstance(img, bytes)

    def test_render_policy_nugget(self):
        img = card_image.png_for("nug-aup_5-1", self.org)
        self.assertIsInstance(img, bytes)

    def test_alt_text(self):
        alt = card_image.alt_text("nug-traffic_light-1", self.org)
        self.assertIn("Quick tip", alt)

    def test_content_hash_stable(self):
        h1 = nuggets.content_hash(self.org, "nug-traffic_light-1")
        h2 = nuggets.content_hash(self.org, "nug-traffic_light-1")
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 8)


class ResetClearsNuggetsTests(TestCase):
    """The reset commands include NuggetDelivery in the tables they clear."""

    def test_nugget_delivery_in_reset_tables(self):
        from .management.commands.reset_slack_progress import BY_ORG
        self.assertIn(NuggetDelivery, BY_ORG)


class AllowedNowTests(TestCase):
    """_allowed_now returns the right number of slots by time of day."""

    @override_settings(NUGGETS_PER_DAY=2)
    def test_morning_before_first_slot(self):
        t = datetime(2026, 12, 14, 8, 0, tzinfo=dt_tz.utc)
        self.assertEqual(nuggets._allowed_now(t), 0)

    @override_settings(NUGGETS_PER_DAY=2)
    def test_at_first_slot(self):
        t = datetime(2026, 12, 14, 10, 0, tzinfo=dt_tz.utc)
        self.assertEqual(nuggets._allowed_now(t), 1)

    @override_settings(NUGGETS_PER_DAY=2)
    def test_at_second_slot(self):
        t = datetime(2026, 12, 14, 15, 0, tzinfo=dt_tz.utc)
        self.assertEqual(nuggets._allowed_now(t), 2)

    @override_settings(NUGGETS_PER_DAY=2)
    def test_after_last_hour(self):
        t = datetime(2026, 12, 14, 21, 0, tzinfo=dt_tz.utc)
        self.assertEqual(nuggets._allowed_now(t), 0)

    @override_settings(NUGGETS_PER_DAY=2)
    def test_saturday(self):
        sat = datetime(2026, 12, 12, 12, 0, tzinfo=dt_tz.utc)
        self.assertEqual(sat.weekday(), 5)
        self.assertEqual(nuggets._allowed_now(sat), 0)
