"""
Provets mejl (fleet/nurture.py) och det nya välkomstmejlet: rätt steg vid rätt
tid, en gång, bara till dem som ska ha dem, och svenska först med arabiska under.
"""

from __future__ import annotations

import re
from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from fleet import email_layout, notifications, nurture, outreach_templates, trials
from fleet.models import (
    ClientActivity,
    CompanyProfile,
    License,
    OutboxMessage,
    ReferralCode,
    Trial,
)
from fleet.tests.base import FleetTestCase

ARABIC = re.compile(r"[؀-ۿ]")


def daytime(days_ago: float = 0):
    """Klockan 10 svensk tid, för att stegen bara går dagtid."""
    local = timezone.localtime() - timedelta(days=days_ago)
    return local.replace(hour=10, minute=0, second=0, microsecond=0)


@override_settings(DEVICE_UNLIMITED_EMAILS=["apple@taxitips.se"], OUTREACH_SENDER_PHONE="010-123 45 67",
                   FLEET_REFERRALS_VISIBLE=True)
class NurtureTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        self.now = daytime()
        self.n = 0

    def trial(self, *, age_days: float, source=Trial.Source.SELF_SIGNUP, county="12",
              email="ali@provtaxi.test", status=Trial.Status.ACTIVE):
        self.n += 1
        company = self.make_company(name="Provtaxi AB", org_number=f"55600{self.n:05d}", status="inactive")
        company.email = email
        company.save(update_fields=["email"])
        self.make_owner(company)
        started = self.now - timedelta(days=age_days)
        trial = Trial.objects.create(
            company_id=company.id, org_key=f"PNR:{company.id.hex[:10]}", source=source,
            requires_payment_method=False, status=status, started_at=started,
            ends_at=started + timedelta(days=trials.TRIAL_DAYS),
        )
        if county:
            from fleet import licensing

            licensing.create_membership_license(
                company_id=company.id, base_county=county, status=License.Status.TRIAL, trial=trial,
            )
        return company, trial

    def tip(self, *, county="12", hours_ago=3, title=None, pushed=True):
        from core.models import Opportunity

        self.n += 1
        at = self.now - timedelta(hours=hours_ago)
        return Opportunity.objects.create(
            external_id=f"nurture-{self.n}", kind="transit", county_code=county,
            title=title or f"Pendeltåg {2200 + self.n} är inställt från Flemingsberg",
            demand_score=50, notified_at=at if pushed else None, computed_at=at,
        )

    def seen(self, company, hours_ago):
        ClientActivity.objects.create(
            subject_kind="user", subject_id=company.id, company_id=company.id,
            last_seen_at=self.now - timedelta(hours=hours_ago),
        )

    def rows(self, category=None):
        rows = OutboxMessage.objects.all()
        return list(rows.filter(category=category) if category else rows)

    def assert_bilingual(self, row):
        swedish, sep, arabic = row.body.partition(notifications.SEPARATOR)
        self.assertTrue(sep, row.body)
        self.assertFalse(ARABIC.search(swedish))
        self.assertTrue(ARABIC.search(arabic))
        # Lätt svenska, som säljmejlen (fleet/outreach_templates.py).
        prose = re.sub(r"https?://\S+", "", swedish)
        prose = "\n".join(line for line in prose.splitlines() if not line.startswith("- "))
        self.assertLess(outreach_templates.lix(prose), outreach_templates.LIX_MAX, swedish)
        self.assertLessEqual(outreach_templates.longest_sentence(prose), outreach_templates.SENTENCE_MAX_WORDS)

    # -- dag 2 ---------------------------------------------------------------

    def test_day_two_lists_real_pushed_tips_once(self):
        company, trial = self.trial(age_days=2.2)
        self.tip(hours_ago=2)
        self.tip(hours_ago=5)
        self.tip(hours_ago=30)               # äldre än ett dygn
        self.tip(hours_ago=1, pushed=False)  # aldrig pushat
        self.tip(county="01", hours_ago=1)   # annat län
        self.assertEqual(nurture.send_step(trial, self.now), "trial_nudge_missed")
        row = self.rows("trial_nudge_missed")[0]
        self.assertEqual(row.subject, "Du har missat tips")
        self.assertEqual(row.to_address, "ali@provtaxi.test")
        self.assertEqual(row.body.count("\n- "), 2)
        self.assertIn("Skåne län", row.body)
        self.assert_bilingual(row)
        self.assertEqual(nurture.send_step(trial, self.now + timedelta(days=1)), "already_sent")
        self.assertEqual(len(self.rows("trial_nudge_missed")), 1)

    def test_day_two_is_skipped_when_the_app_was_used_or_nothing_was_pushed(self):
        company, trial = self.trial(age_days=2.5)
        self.assertEqual(nurture.send_step(trial, self.now), "no_tips")
        self.tip(hours_ago=2)
        self.tip(hours_ago=3)
        self.seen(company, hours_ago=5)
        self.assertEqual(nurture.send_step(trial, self.now), "active")
        self.assertEqual(self.rows(), [])

    def test_day_two_needs_a_county(self):
        company, trial = self.trial(age_days=2.5, county="")
        self.tip(hours_ago=2)
        self.tip(hours_ago=3)
        self.assertEqual(nurture.send_step(trial, self.now), "no_tips")

    def test_an_older_trial_does_not_get_the_day_two_mail_late(self):
        company, trial = self.trial(age_days=5)
        self.tip(hours_ago=2)
        self.tip(hours_ago=3)
        self.assertEqual(nurture.send_step(trial, self.now), "")

    # -- dag 7 ---------------------------------------------------------------

    def test_day_seven_counts_the_week_and_carries_the_referral_code(self):
        company, trial = self.trial(age_days=7.1)
        self.seen(company, hours_ago=1)   # skickas även till den som använder appen
        self.tip(hours_ago=20)
        self.tip(hours_ago=50)
        self.tip(hours_ago=8 * 24)  # utanför veckan
        self.tip(hours_ago=4, pushed=False)
        self.assertEqual(nurture.send_step(trial, self.now), "trial_week")
        row = self.rows("trial_week")[0]
        self.assertIn("I Skåne län kom 3 tips den här veckan.", row.body)
        self.assertIn("Appen skickade 2 av dem som notis.", row.body)
        self.assertIn("Ett exempel", row.body)
        code = ReferralCode.objects.get(company_id=company.id).code
        self.assertIn(f"Din kod: {code}", row.body)
        self.assertIn(f"https://taxitips.se/appen?ref={code}&utm_source=kollega", row.body)
        self.assert_bilingual(row)

    def test_only_one_nurture_mail_per_trial_and_day(self):
        company, trial = self.trial(age_days=7.1)
        notifications.queue(
            category="trial_nudge_missed", company_id=company.id, to_address="ali@provtaxi.test",
            subject="s", body="b", key_parts=(company.id, trial.id),
        )
        self.assertEqual(nurture.send_step(trial, self.now), "mailed_today")
        OutboxMessage.objects.update(created_at=timezone.now() - timedelta(days=2))
        self.assertEqual(nurture.send_step(trial, self.now), "trial_week")

    # -- dag 14 --------------------------------------------------------------

    def test_day_fourteen_only_when_inactive_five_days(self):
        company, trial = self.trial(age_days=14.2)
        self.seen(company, hours_ago=4 * 24)
        self.assertEqual(nurture.send_step(trial, self.now), "active")
        ClientActivity.objects.update(last_seen_at=self.now - timedelta(days=6))
        self.assertEqual(nurture.send_step(trial, self.now), "trial_check_in")
        row = self.rows("trial_check_in")[0]
        self.assertEqual(row.subject, "Fungerar appen för dig?")
        self.assertIn("010-123 45 67", row.body)
        self.assert_bilingual(row)

    # -- efter slutet --------------------------------------------------------

    def test_winback_a_week_after_an_expired_trial_with_a_new_link(self):
        company, trial = self.trial(age_days=40, status=Trial.Status.ENDED)
        Trial.objects.filter(id=trial.id).update(
            ends_at=self.now - timedelta(days=7, hours=3), ended_reason="trial_period_over",
        )
        trial.refresh_from_db()
        self.assertEqual(nurture.send_step(trial, self.now), "trial_winback")
        row = self.rows("trial_winback")[0]
        self.assertIn("https://taxitips.se/fortsatt#t=", row.body)
        self.assert_bilingual(row)
        self.assertEqual(nurture.send_step(trial, self.now + timedelta(hours=30)), "already_sent")

    def test_no_winback_for_a_paying_company_or_a_trial_ended_by_staff(self):
        company, trial = self.trial(age_days=40, status=Trial.Status.ENDED)
        Trial.objects.filter(id=trial.id).update(
            ends_at=self.now - timedelta(days=7, hours=3), ended_reason="trial_period_over",
        )
        trial.refresh_from_db()
        self.make_subscription(company)
        self.assertEqual(nurture.send_step(trial, self.now), "came_back")
        Trial.objects.filter(id=trial.id).update(ended_reason="ended_by_staff")
        trial.refresh_from_db()
        self.assertEqual(nurture.send_step(trial, self.now), "")

    # -- vilka som får mejlen --------------------------------------------------

    def test_coupon_and_sales_trials_review_accounts_and_archived_get_nothing(self):
        _, coupon = self.trial(age_days=7.1, source=Trial.Source.COUPON)
        _, sales = self.trial(age_days=7.1, source=Trial.Source.SALES)
        _, review = self.trial(age_days=7.1, email="apple@taxitips.se")
        archived_company, archived = self.trial(age_days=7.1)
        CompanyProfile.objects.filter(company_id=archived_company.id).update(archived_at=timezone.now())
        _, no_address = self.trial(age_days=7.1, email="")
        report = nurture.tick(self.now)
        self.assertEqual(self.rows(), [], report)
        self.assertEqual(report.get("no_recipient"), 3, report)
        for trial in (coupon, sales):
            self.assertEqual(nurture.due_step(trial, self.now), "trial_week")  # rätt steg, fel källa

    def test_nothing_at_night(self):
        self.trial(age_days=7.1)
        night = self.now.replace(hour=2)
        self.assertEqual(nurture.tick(night), {"skipped": "night"})
        self.assertEqual(self.rows(), [])

    def test_fleet_tick_runs_the_steps(self):
        company, trial = self.trial(age_days=7.1)
        Trial.objects.filter(id=trial.id).update(started_at=timezone.now() - timedelta(days=7, hours=2))
        out = StringIO()
        with self.settings(FLEET_OUTBOX_SENDER=""):
            from unittest import mock

            with mock.patch("fleet.nurture.in_send_hours", return_value=True):
                call_command("fleet_tick", stdout=out)
                call_command("fleet_tick", stdout=out)
        self.assertEqual(len(self.rows("trial_week")), 1, out.getvalue())
        self.assertIn("nurture=", out.getvalue())

    def test_new_categories_are_service_mail(self):
        for category in ("trial_nudge_missed", "trial_week", "trial_check_in", "trial_winback",
                         "referral_rewarded"):
            self.assertIn(category, notifications.SERVICE_CATEGORIES)
            self.assertFalse(notifications.is_marketing(category))


@override_settings(FLEET_REFERRALS_VISIBLE=True)
class WelcomeMailTests(FleetTestCase):
    def test_short_mail_with_personal_link_and_referral_code(self):
        company = self.make_company(status="inactive")
        trial = trials.create_trial(
            company_id=company.id, country="SE", org_number=company.org_number,
            source=Trial.Source.SELF_SIGNUP, requires_payment_method=False,
        )
        trial = trials.start_trial(trial)
        row = notifications.trial_started(company.id, "ali@provtaxi.test", trial)
        self.assertEqual(row.subject, "Välkommen – provperioden har startat")
        self.assertIn("https://taxitips.se/fortsatt#t=", row.body)
        self.assertNotIn("portal", row.body)
        self.assertNotIn("Bjud in förarna", row.body)
        code = ReferralCode.objects.get(company_id=company.id).code
        self.assertIn(f"Din kod: {code}", row.body)
        self.assertIn(notifications._swedish_day(timezone.localtime(trial.ends_at)), row.body)
        swedish, _, arabic = row.body.partition(notifications.SEPARATOR)
        self.assertTrue(ARABIC.search(arabic))
        self.assertIn(code, arabic)
        prose = re.sub(r"https?://\S+", "", swedish)
        self.assertLess(outreach_templates.lix(prose), outreach_templates.LIX_MAX)
        self.assertLessEqual(len(swedish.split()), 90)

    @override_settings(FLEET_REFERRALS_VISIBLE=False)
    def test_no_referral_line_while_the_app_lacks_the_code_field(self):
        company = self.make_company(status="inactive")
        trial = Trial(id=company.id, ends_at=timezone.now() + timedelta(days=30), vehicle_limit=1)
        row = notifications.trial_started(company.id, "ali@provtaxi.test", trial)
        self.assertNotIn("Tipsa en kollega", row.body)
        self.assertNotIn("?ref=", row.body)
        self.assertFalse(ReferralCode.objects.filter(company_id=company.id).exists())

    def test_arabic_paragraphs_render_right_to_left(self):
        company = self.make_company(status="inactive")
        trial = Trial(id=company.id, ends_at=timezone.now() + timedelta(days=30), vehicle_limit=1)
        row = notifications.trial_started(company.id, "ali@provtaxi.test", trial)
        html = email_layout.from_text(row.subject, row.body, row.payload)
        self.assertIn('dir="rtl"', html)
        self.assertIn("كيف تبدأ", html)
