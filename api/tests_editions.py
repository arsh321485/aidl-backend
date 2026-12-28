"""Editions (company, hospital), cards per person, departments, shifts and the audit record."""

import csv
import io
import json
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import (admin_setup, audit_record, billing, card_approval, card_image, editions, org_deletion, package_delivery,
               plans, programme)
from .models import (Acknowledgement, AIDLUser, CardApproval, DeletionRequest, Organization, PackageDelivery,
                     ProblemReport)

IST = 19800


def nos(cards):
    return [c["no"] for c in cards]


class FakeSlack:
    """Slack's scheduling: remembers what is waiting to be posted."""

    def __init__(self):
        self.waiting, self.posted, self.n, self.refuse = {}, [], 0, set()

    def __call__(self, method, token="", **kw):
        body = kw.get("json") or {}
        if method in self.refuse:
            return {"ok": False, "error": "no"}
        if method == "conversations.open":
            return {"ok": True, "channel": {"id": "D1"}}
        if method == "users.info":
            return {"ok": True, "user": {"tz_offset": IST}}
        if method == "chat.postMessage":
            self.posted.append(body)
            return {"ok": True, "ts": "1.1"}
        if method == "chat.scheduleMessage":
            self.n += 1
            self.waiting[f"Q{self.n}"] = body
            return {"ok": True, "scheduled_message_id": f"Q{self.n}"}
        if method == "chat.deleteScheduledMessage":
            return {"ok": self.waiting.pop(body["scheduled_message_id"], None) is not None}
        return {"ok": True}


@override_settings(SLACK_REPLY_SYNC=True, CARD_IMAGE_PREDRAW=False)
class Base(TestCase):
    sector, plan = "hospital", "basic"

    def setUp(self):
        self.org = Organization.objects.create(name="Brightwater", slug="bw", slack_team_id="T9", plan=self.plan,
                                               sector=self.sector, seats_purchased=50)
        self.admin = self.person("Ada Min", role=AIDLUser.Role.ADMIN)
        self.slack = FakeSlack()
        for target, value in (("api.slack_client.slack_api", self.slack), ("api.slack_client.bot_token", lambda org: "x")):
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def person(self, name, **kw):
        key = name.split()[0].lower()
        return AIDLUser.objects.create(**{
            "microsoft_id": f"slack:T9:{key}", "email": f"{key}@bw.example", "full_name": name,
            "role": AIDLUser.Role.LEARNER, "organization_id": str(self.org.pk), "organization_name": self.org.name, **kw})

    def licensed(self, name, **kw):
        return self.person(name, **{"licence_issued": True, "licence_number": f"AIDL-{name[:4]}",
                                    "licence_issued_at": timezone.now(),
                                    "licence_expires_at": timezone.now() + timedelta(days=90), **kw})

    def approve_all(self):
        card_approval.approve_waiting(self.org, self.admin)

    def rows(self, member, status=PackageDelivery.Status.SCHEDULED):
        return list(PackageDelivery.objects.filter(user_id=str(member.pk), status=status).order_by("post_at"))


class LibraryTests(Base):
    def test_cards_fit_what_the_product_uses(self):
        cards = plans.library(self.org)
        self.assertEqual((len(cards), len(plans.categories(self.org)), len(editions.jobs(self.org))), (221, 17, 15))
        self.assertEqual(len({c["no"] for c in cards}), 221)
        topics = {t["code"] for t in plans.categories(self.org)}
        company = set(plans.library()[0])
        for c in cards:
            self.assertTrue(c["no"].startswith("H") and c["title"] and c["hook"] and c["message"] and c["action"], c)
            self.assertIn(c["code"], topics)
            self.assertIn(c["type"], card_image.TYPE_MARK)
            self.assertTrue(company <= set(c))
            self.assertIs(plans.card_by_no(c["no"]), c)
        self.assertEqual(plans.card_by_no("001")["code"], "C01")  # the company library is untouched
        self.assertTrue(card_image.valid_kind("pkg-H019"))

    def test_roles_name_real_cards_topics_and_points(self):
        topics = {t["code"] for t in plans.categories(self.org)}
        for job, _clinical in editions.jobs(self.org):
            role = editions.role_of_job(self.org, job)
            self.assertTrue(all(plans.card_by_no(n) for n in role["first"]), job)
            self.assertTrue(set(role["core"] + role["use"]) <= topics, job)
            self.assertTrue(all(1 <= n <= 15 for n in role["points"]), job)

    def test_every_job_gets_a_full_year_without_repeats(self):
        for plan, total in (("trial", 3), ("basic", 104), ("enterprise", 208)):
            self.org.plan = plan
            for job, _clinical in [("", False), *editions.jobs(self.org)]:
                got = nos(plans.year(self.org, job=job))
                self.assertEqual((len(got), len(set(got))), (total, total), (plan, job))
        self.assertEqual(nos(plans.year(self.org, job="Nurse"))[:3], ["H019", "H079", "H014"])


class EditionTests(Base):
    sector = "company"

    def test_company_is_the_default(self):
        self.assertEqual(Organization().sector, "company")
        self.assertEqual((editions.of(self.org), editions.noun(self.org), editions.jobs(self.org)), ("company", "company", []))
        self.assertIsNone(editions.role(self.org, self.person("Bo", job="Nurse")))
        self.assertEqual(programme.shifts(self.org), [("d", "Day shift", "10:00"), ("e", "Evening shift", "15:00"),
                                                      ("n", "Night shift", "21:00")])

    def test_edition_is_fixed_once_a_card_is_approved(self):
        editions.set_sector(self.org, "hospital")
        self.org.refresh_from_db()
        self.assertEqual((self.org.sector, programme.departments(self.org)[0]), ("hospital", "Emergency"))
        with self.assertRaises(ValueError):
            editions.set_sector(self.org, "bank")
        card_approval.approve_onboarding(self.org, "traffic_light", self.admin)
        with self.assertRaises(ValueError):
            editions.set_sector(self.org, "company")

    def test_basic_covers_every_topic_and_earlier_picks_stay(self):
        codes = {c["no"]: c["code"] for c in plans.library()}
        self.assertEqual(len({codes[n] for n in nos(plans.year(self.org))}), 15)
        self.org.billing = json.dumps({"topics": {"basic": ["C10", "C13"]}})
        self.org.save()
        self.assertEqual({codes[n] for n in nos(plans.year(self.org))[12:]}, {"C10", "C13"})
        with override_settings(BILLING_TEST_MODE=True, BILLING_PROVIDER=""):  # more users on the same plan
            billing.checkout(self.org, self.admin, "basic", [], None, 60)
        self.assertEqual({codes[n] for n in nos(plans.year(self.org))[12:]}, {"C10", "C13"})

    def test_a_running_trial_keeps_the_cards_already_approved(self):
        self.org.plan = "trial"
        self.assertEqual(nos(plans.year(self.org)), ["006", "003", "014"])
        card_approval.approve(self.org, ["006", "001", "003"], self.admin)
        self.assertEqual(nos(card_approval.deliverable(self.org)), ["006", "001", "003"])


class ApprovalTests(Base):
    def test_one_approval_counts_for_every_job(self):
        nurse, porter = self.licensed("Nia Rse", job="Nurse"), self.licensed("Por Ter", job="Porter")
        offered = nos(card_approval.sequence(self.org))
        both = set(nos(plans.year(self.org, nurse))) | set(nos(plans.year(self.org, porter)))
        self.assertEqual((len(offered), set(offered)), (len(both), both))
        self.assertEqual(card_approval.deliverable(self.org, nurse), [])
        self.assertEqual(package_delivery.sync_package(self.org, nurse), {"sent_now": 0, "scheduled": 0})
        card_approval.approve(self.org, ["H014"], self.admin)  # on both jobs' lists
        for member in (nurse, porter):
            self.assertEqual(nos(card_approval.deliverable(self.org, member)), ["H014"])
            package_delivery.sync_package(self.org, member)
            self.assertEqual([r.card_no for r in self.rows(member, PackageDelivery.Status.SENT)], ["H014"])
        self.approve_all()  # postponed, not dropped
        package_delivery.sync_package(self.org, nurse)
        got = {r.card_no for r in PackageDelivery.objects.filter(user_id=str(nurse.pk))}
        self.assertEqual(got, set(nos(plans.year(self.org, nurse))))

    def test_a_new_job_on_the_team_waits_for_approval(self):
        self.person("Nia Rse", job="Nurse")
        self.approve_all()
        self.assertEqual(card_approval.counts(self.org)["waiting"], 0)
        self.licensed("Por Ter", job="Porter")
        self.assertGreater(card_approval.counts(self.org)["waiting"], 0)

    def test_skip_and_swap(self):
        nurse = self.person("Nia Rse", job="Nurse")
        card_approval.skip(self.org, "H019", self.admin)
        new = card_approval.swap(self.org, "H079", self.admin)
        self.assertEqual(new["code"], "H07")
        mine = card_approval.sequence(self.org, member=nurse)
        self.assertEqual((mine[0]["approval"], mine[1]["no"]), ("skipped", new["no"]))
        self.assertEqual(len(mine), 104)

    def test_a_card_swapped_in_is_not_sent_twice(self):
        nurse = self.person("Nia Rse", job="Nurse")
        year = nos(plans.year(self.org, nurse))
        CardApproval.objects.create(organization_id=str(self.org.pk), card_key=f"pkg:{year[0]}", status="skipped",
                                    replacement_no=year[5])
        got = nos(card_approval.sequence(self.org, member=nurse))
        self.assertEqual((got[0], len(got), len(set(got))), (year[5], 103, 103))


class DeliveryTests(Base):
    def setUp(self):
        super().setUp()
        self.nurse = self.licensed("Nia Rse", job="Nurse")
        self.person("Por Ter", job="Porter")
        self.approve_all()

    def local(self, row):
        return row.post_at + timedelta(seconds=IST)

    def test_sent_at_the_shift_time_in_the_persons_time_zone(self):
        programme.set_person(self.org, self.admin, self.nurse, shift="n")
        package_delivery.sync_package(self.org, self.nurse)
        rows = self.rows(self.nurse)
        self.assertEqual(len(rows), 103)
        self.assertEqual({(self.local(r).strftime("%H:%M"), self.local(r).weekday() in (0, 3)) for r in rows},
                         {("21:00", True)})
        self.assertIn("of 104", json.dumps(self.slack.posted[0]))

    def test_a_new_job_changes_only_unsent_cards(self):
        package_delivery.sync_package(self.org, self.nurse)
        for row in self.rows(self.nurse)[:9]:  # Slack has posted these
            del self.slack.waiting[row.scheduled_message_id]
            row.status = PackageDelivery.Status.SENT
            row.save()
        before = {r.card_no for r in self.rows(self.nurse, PackageDelivery.Status.SENT)}
        programme.set_person(self.org, self.admin, self.nurse, job="Porter")
        self.nurse.refresh_from_db()
        self.assertEqual({r.card_no for r in self.rows(self.nurse, PackageDelivery.Status.SENT)}, before)
        rest = [r.card_no for r in self.rows(self.nurse)]
        self.assertEqual(rest, [n for n in nos(plans.year(self.org, self.nurse)) if n not in before][:94])
        self.assertEqual(len(before) + len(rest), 104)
        self.assertEqual(len(self.slack.waiting), sum(bool(r.scheduled_message_id) for r in self.rows(self.nurse)))

    def test_changing_a_shift_time_moves_scheduled_cards(self):
        package_delivery.sync_package(self.org, self.nurse)
        days = [self.local(r).date() for r in self.rows(self.nurse)]
        self.assertEqual({self.local(r).strftime("%H:%M") for r in self.rows(self.nurse)}, {"08:00"})
        programme.set_shift_time(self.org, "e", "16:00")  # not this person's shift
        self.assertEqual({self.local(r).strftime("%H:%M") for r in self.rows(self.nurse)}, {"08:00"})
        programme.set_shift_time(self.org, "d", "07:30")
        rows = self.rows(self.nurse)
        self.assertEqual([self.local(r).date() for r in rows], days)
        self.assertEqual({self.local(r).strftime("%H:%M") for r in rows[1:]}, {"07:30"})
        self.assertEqual(sorted(r.scheduled_message_id for r in rows if r.scheduled_message_id), sorted(self.slack.waiting))
        for r in rows:
            if r.scheduled_message_id:
                self.assertEqual(self.slack.waiting[r.scheduled_message_id]["post_at"], int(r.post_at.timestamp()))

    def test_moving_never_loses_a_card(self):
        package_delivery.sync_package(self.org, self.nurse)
        self.slack.refuse = {"chat.deleteScheduledMessage"}
        before = [(r.post_at, r.scheduled_message_id) for r in self.rows(self.nurse) if r.scheduled_message_id]
        programme.set_person(self.org, self.admin, self.nurse, shift="e")
        self.assertEqual([(r.post_at, r.scheduled_message_id) for r in self.rows(self.nurse) if r.scheduled_message_id],
                         before)  # Slack kept them, so AIDL does too
        self.slack.refuse = {"chat.scheduleMessage"}
        programme.set_person(self.org, self.admin, self.nurse, shift="n")
        self.assertEqual(len(self.rows(self.nurse)), 103)
        self.slack.refuse = set()
        package_delivery.schedule_due(self.org)  # the daily job hands them to Slack again
        self.assertEqual(sorted(r.scheduled_message_id for r in self.rows(self.nurse) if r.scheduled_message_id),
                         sorted(self.slack.waiting))
        self.assertGreater(len(self.slack.waiting), 20)

    def test_post_times_takes_minutes(self):
        start = datetime(2026, 10, 14, 12, 0, tzinfo=dt_timezone.utc)
        times = package_delivery.post_times(start, 2, {"days": (0, 3), "hour": 7, "minute": 45})
        self.assertEqual([t.strftime("%a %H:%M") for t in times], ["Thu 07:45", "Mon 07:45"])


class ProgrammeTests(Base):
    sector, plan = "company", "enterprise"

    def test_departments(self):
        self.person("Sal Es", department="Sales")
        with self.assertRaisesMessage(ValueError, "1 person is still in Sales. Move them first."):
            programme.set_departments(self.org, ["Finance"])
        self.assertEqual(programme.set_departments(self.org, [" Sales ", "sales", "", "Field  team"]), ["Sales", "Field team"])
        self.org.refresh_from_db()
        self.assertEqual(programme.departments(self.org), ["Sales", "Field team"])
        with self.assertRaises(ValueError):
            programme.set_departments(self.org, [" "])

    def test_save_keeps_what_someone_else_saved(self):
        stale = Organization.objects.get(pk=self.org.pk)
        programme.save(self.org, lights={"r": ["Merger plans"]})
        programme.set_shift_time(stale, "e", "16:15")
        self.org.refresh_from_db()
        self.assertEqual(programme.get(self.org), {"lights": {"r": ["Merger plans"]}, "times": {"e": "16:15"}})
        self.assertEqual(programme.card_time(self.org, AIDLUser(shift="e")), "16:15")

    def test_shift_time_must_be_a_full_time(self):
        for bad in ("", "7:30", "24:00", "10:60", "10:00\n", "ten"):
            with self.assertRaises(ValueError):
                programme.set_shift_time(self.org, "d", bad)
        with self.assertRaises(ValueError):
            programme.set_shift_time(self.org, "x", "10:00")

    def test_the_hour_chosen_with_advanced_is_the_day_shift(self):
        self.org.billing = json.dumps({"schedule": {"days": [0, 1, 2, 3], "hour": 9}})
        self.org.save()
        self.assertEqual(plans.schedule_of(self.org), {"days": (0, 1, 2, 3), "hour": 9})
        self.assertEqual(plans.schedule_of(self.org, AIDLUser(shift="n"))["hour"], 21)
        programme.set_shift_time(self.org, "d", "07:30")
        self.assertEqual(plans.schedule_of(self.org), {"days": (0, 1, 2, 3), "hour": 7, "minute": 30})
        self.assertIn("07:30", plans.cadence(self.org))
        self.assertEqual(billing.catalog(self.org)["schedule"], {"days": [0, 1, 2, 3], "hour": 7})
        billing.activate(self.org, "enterprise", [], {"days": [0, 1, 2, 4], "hour": 7}, None, self.admin, how="test_mode")
        self.assertEqual(programme.card_time(self.org), "07:30")  # only the days changed
        billing.activate(self.org, "enterprise", [], {"days": [0, 1, 2, 4], "hour": 11}, None, self.admin, how="test_mode")
        self.assertEqual(programme.card_time(self.org), "11:00")

    def test_leads_see_and_change_only_their_department(self):
        lead = self.person("Lea Der", department="Sales", leads_department=True)
        mine, other = self.person("Sal Es", department="Sales"), self.person("Fin Ance", department="Finance")
        self.assertEqual(set(programme.team(self.org, lead)), {lead, mine})
        self.assertEqual(set(programme.team(self.org, self.admin)), {lead, mine, other})
        self.assertEqual(list(programme.team(self.org, mine)), [])
        elsewhere = Organization.objects.create(name="Else", slug="else")
        self.assertEqual(list(programme.team(elsewhere, self.admin)), [])
        programme.set_person(self.org, lead, mine, shift="e")
        mine.refresh_from_db()
        self.assertEqual(mine.shift, "e")
        for who, values in ((other, {"shift": "e"}), (mine, {"department": "Finance"}), (mine, {"leads": True}),
                            (self.admin, {"shift": "e"})):
            with self.assertRaises(ValueError):
                programme.set_person(self.org, lead, who, **values)
        with self.assertRaises(ValueError):
            programme.set_person(self.org, mine, mine, shift="n")

    def test_set_person_checks_every_value(self):
        p = self.person("Sal Es")
        for values in ({"job": "Nurse"}, {"department": "Moon"}, {"shift": "x"}, {"leads": True}):
            with self.assertRaises(ValueError):
                programme.set_person(self.org, self.admin, p, **values)
        programme.set_person(self.org, self.admin, p, department="Sales", leads=True)
        p.refresh_from_db()
        self.assertEqual((p.department, p.leads_department, p.role), ("Sales", True, AIDLUser.Role.LEARNER))
        programme.set_person(self.org, self.admin, p, department="")
        p.refresh_from_db()
        self.assertEqual((p.department, p.leads_department), ("", False))

    def test_by_department(self):
        self.licensed("Sal Es", department="Sales")
        self.person("Sam Es", department="Sales")
        self.licensed("Fin Ance", department="Finance", licence_expires_at=timezone.now() - timedelta(days=1))
        self.person("No Where")
        self.assertEqual(programme.by_department(self.org), [{"name": "Sales", "people": 2, "licensed": 1},
                                                             {"name": "Finance", "people": 1, "licensed": 0}])


class AuditRecordTests(Base):
    def setUp(self):
        super().setUp()
        from .aup_store import save_card

        self.old = save_card(self.org, 1, "Your AI use is not private", ["Old line"])["version"]
        self.new = save_card(self.org, 1, "Your AI use is not private", ["New line"])["version"]
        card_approval.approve_onboarding(self.org, "traffic_light", self.admin)
        self.nia = self.licensed("Nia Rse", job="Nurse", department="Surgery", quick_checks=json.dumps(
            {"traffic_light": {"first": True, "at": "2026-12-01T10:00:00"}, "aup_1": {"first": False}}))
        self.ack(self.nia, "traffic_light", "v1")
        self.ack(self.nia, "aup_1", self.old)

    def ack(self, member, item, version):
        Acknowledgement.objects.create(organization_id=str(self.org.pk), user_id=str(member.pk), item=item, version=version)

    def record(self, viewer=None):
        head, *rows = audit_record.rows(self.org, viewer)
        return [dict(zip(head, r)) for r in rows]

    def test_one_line_per_person_and_item(self):
        rows = self.record()
        self.assertEqual([r["Item"] for r in rows], ["Traffic Light Check", "The Highway Code",
                                                     "Policy 1. Your AI use is not private"])
        tl, hc, policy = rows
        self.assertEqual((tl["Organization"], tl["Job"], tl["Department"], tl["Status"], tl["Current version"],
                          tl["Agreed version"], tl["Quick check"], tl["Licence status"], tl["How they agreed"]),
                         ("Brightwater", "Nurse", "Surgery", "Agreed", "1", "1", "Right first time", "Valid",
                          "On their own screen"))
        self.assertRegex(tl["Version approved on"], r"^\d{4}-\d\d-\d\d$")
        self.assertEqual((hc["Status"], hc["Agreed version"], hc["Agreed on"], hc["Version approved on"]), ("Not yet", "", "", ""))
        self.assertEqual((policy["Status"], policy["Current version"], policy["Agreed version"], policy["Quick check"]),
                         ("Agreed to an older version", f"2 ({self.new})", self.old, "Right after another try"))
        self.ack(self.nia, "aup_1", self.new)
        self.assertEqual(self.record()[2]["Status"], "Agreed")

    def test_people_who_left_and_department_leads(self):
        gone = self.licensed("Gon E", slack_left_at=timezone.now())
        self.ack(gone, "traffic_light", "v1")
        self.licensed("Never Agreed", slack_left_at=timezone.now())
        rows = [r for r in self.record(self.admin) if r["Name"] == "Gon E"]
        self.assertEqual([(r["Item"], r["Licence status"], bool(r["Left on"])) for r in rows],
                         [("Traffic Light Check", "Left", True), ("The Highway Code", "Left", True)])
        self.assertFalse([r for r in self.record(self.admin) if r["Name"] == "Never Agreed"])
        self.person("Med Ic", department="Medicine")
        lead = self.person("Lea Der", department="Surgery", leads_department=True)
        self.assertEqual({r["Name"] for r in self.record(lead)}, {"Lea Der", "Nia Rse"})
        self.assertEqual(self.record(gone), [])

    def test_on_hold_when_licensing_says_so(self):
        with patch("api.licensing.is_held", create=True, return_value=True):
            self.assertEqual({r["Licence status"] for r in self.record()}, {"On hold"})

    def test_company_has_no_job_column(self):
        Organization.objects.filter(pk=self.org.pk).update(sector="company")
        self.org.refresh_from_db()
        self.assertNotIn("Job", audit_record.rows(self.org)[0])

    def test_csv_is_safe_in_a_spreadsheet(self):
        for name in ('=HYPERLINK("http://x","y")', "+1", "-1", "@SUM(A1)", "\t=1", " =1"):
            AIDLUser.objects.filter(pk=self.nia.pk).update(full_name=name)
            text = audit_record.csv_text(self.org)
            self.assertTrue(text.startswith("\ufeffOrganization,Name"))
            row = list(csv.reader(io.StringIO(text[1:], newline="")))[1]
            self.assertEqual(row[1], "'" + name)
        self.assertIn("\r\n", text)


class CleanUpTests(Base):
    def setUp(self):
        super().setUp()
        self.nia = self.licensed("Nia Rse", job="Nurse", department="Surgery", shift="n", leads_department=True,
                                 quick_checks='{"traffic_light": {"first": true}}')
        programme.save(self.org, times={"d": "09:00"})
        ProblemReport.objects.create(organization_id=str(self.org.pk), user_id=str(self.nia.pk), kind="data")
        ProblemReport.objects.create(organization_id="other", user_id="x", kind="data")

    def test_fresh_reset(self):
        admin_setup.reset(self.org, fresh=True)
        self.nia.refresh_from_db()
        self.org.refresh_from_db()
        self.assertEqual((self.nia.job, self.nia.department, self.nia.shift, self.nia.leads_department,
                          self.nia.quick_checks, self.org.programme), ("", "", "", False, "", ""))
        self.assertEqual(self.org.sector, "hospital")
        self.assertEqual(list(ProblemReport.objects.values_list("organization_id", flat=True)), ["other"])

    def test_a_plain_reset_keeps_people_where_they_work(self):
        admin_setup.reset(self.org)
        self.nia.refresh_from_db()
        self.assertEqual((self.nia.job, ProblemReport.objects.count()), ("Nurse", 2))

    def test_deletion(self):
        req = DeletionRequest.objects.create(organization_id=str(self.org.pk), organization_name="B",
                                             scheduled_at=timezone.now())
        with patch("api.slack_client.bot_token", lambda org: ""):
            org_deletion.execute_deletion(req)
        self.assertEqual(list(ProblemReport.objects.values_list("organization_id", flat=True)), ["other"])
        self.assertFalse(AIDLUser.objects.filter(organization_id=str(self.org.pk)).exists())


class NeedsTests(Base):
    def test_start_waits_for_what_the_policy_needs(self):
        with patch("api.policy_cards.needs", create=True, return_value=[]):
            self.assertFalse(admin_setup.can_start(self.org))
            for item in card_approval.ONBOARDING:
                card_approval.approve_onboarding(self.org, item, self.admin)
            self.assertTrue(admin_setup.can_start(self.org))
        with patch("api.policy_cards.needs", create=True, return_value=[{"id": "contact"}]):
            self.assertFalse(admin_setup.can_start(self.org))
            self.assertEqual(admin_setup.summary(self.org)["needs"], [{"id": "contact"}])


class NuggetWordsTests(Base):
    def test_the_editions_own_words(self):
        from . import nuggets

        light = ("RED · STOP", "Someone could be identified.", "#E23A2E", "", "", ["Scans"], "Stop.")
        with patch("api.card_image.traffic", create=True, return_value={"lights": [light]}), \
                patch("api.nuggets._own_types", return_value={"r": ["Ward whiteboard photos"], "a": ["Rotas"]}):
            tips = nuggets.series(self.org, "traffic_light")
        self.assertEqual((tips[0]["title"], tips[0]["points"]), ("Red light", ["Scans", "Ward whiteboard photos"]))
