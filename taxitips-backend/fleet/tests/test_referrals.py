"""
Värvning (fleet/referrals.py), gratisdagar (sales.apply_free_days), var kunden
kom ifrån (registreringen) och adminens nya fält.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import timedelta
from unittest import mock

from django.test import Client, override_settings
from django.utils import timezone

from billing.models import CompanyMember
from fleet import accounts, notifications, referrals, sales, trials
from fleet.models import (
    AuditEvent,
    BankIdIdentity,
    ClientActivity,
    CompanyProfile,
    CouponRedemption,
    License,
    OutboxMessage,
    Referral,
    ReferralCode,
    Subscription,
    Trial,
)
from fleet.tests.base import FleetTestCase
from fleet.tests.test_accounts import SECRET, jwt
from fleet.tests.test_bankid import proxy
from fleet.tests.test_sales import FakeStripe, stripe_connected

ARABIC = re.compile(r"[؀-ۿ]")


class ReferralFixture(FleetTestCase):
    def setUp(self):
        super().setUp()
        self.n = 0

    def company_with_trial(self, *, pnr_key=None, started_days_ago=3, county="12"):
        """Ett självregistrerat BankID-bolag: ägare, legitimering, pågående prov med en plats."""
        self.n += 1
        company = self.make_company(name=f"Taxi {self.n}", org_number=f"55700{self.n:05d}", status="inactive")
        CompanyProfile.objects.filter(company_id=company.id).update(org_number="")
        owner = self.make_owner(company)
        if pnr_key is not False:
            BankIdIdentity.objects.create(
                user_id=owner.user_id, pnr_key=pnr_key or uuid.uuid4().hex[:32],
                full_name="Ali Hassan", verified_at=timezone.now(),
            )
        started = timezone.now() - timedelta(days=started_days_ago)
        trial = Trial.objects.create(
            company_id=company.id, org_key=f"PNR:{uuid.uuid4().hex[:12]}",
            source=Trial.Source.SELF_SIGNUP, requires_payment_method=False,
            status=Trial.Status.ACTIVE, started_at=started, ends_at=started + timedelta(days=30),
        )
        from fleet import membership

        membership.create_trial_membership(
            company_id=company.id, trial=trial, assignee_user_id=owner.user_id, base_county=county,
        )
        return company, owner, trial


class FreeDaysTests(ReferralFixture):
    def test_open_trial_is_extended(self):
        company, _, trial = self.company_with_trial()
        before = trial.ends_at
        grant = sales.apply_free_days(company, 30, reason="värvning", actor_kind="system")
        trial.refresh_from_db()
        self.assertEqual(grant.effect, CouponRedemption.Effect.TEMPORARY_ACCESS)
        self.assertEqual(trial.ends_at, before + timedelta(days=30))
        event = AuditEvent.objects.get(action="free_days_granted", company_id=company.id)
        self.assertEqual((event.detail["days"], event.detail["reason"]), (30, "värvning"))

    def test_paying_without_stripe_extends_the_period(self):
        data = self.full_setup()
        before = data["subscription"].current_period_end
        grant = sales.apply_free_days(data["company"], 30, reason="värvning", actor_kind="system")
        data["subscription"].refresh_from_db()
        self.assertEqual(grant.effect, CouponRedemption.Effect.PERIOD_EXTENDED)
        self.assertEqual(data["subscription"].current_period_end, before + timedelta(days=30))

    @override_settings(STRIPE_SECRET_KEY="sk_test_x", STRIPE_ALLOW_LIVE="")
    def test_paying_in_stripe_moves_the_next_charge(self):
        data = self.full_setup()
        Subscription.objects.filter(id=data["subscription"].id).update(
            stripe_customer_id="cus_fake", stripe_subscription_id="sub_live",
        )
        fake = FakeStripe()
        with stripe_connected(fake):
            grant = sales.apply_free_days(data["company"], 30, reason="värvning", actor_kind="system")
        self.assertEqual(grant.effect, CouponRedemption.Effect.BILLING_DEFERRED)
        modify = [c for c in fake.calls if c[0] == "Subscription.modify"][0]
        self.assertEqual(modify[2]["proration_behavior"], "none")

    def test_paying_in_stripe_without_stripe_is_refused(self):
        data = self.full_setup()
        Subscription.objects.filter(id=data["subscription"].id).update(stripe_subscription_id="sub_live")
        with self.assertRaises(sales.SalesError) as caught:
            sales.apply_free_days(data["company"], 30, reason="värvning", actor_kind="system")
        self.assertEqual(caught.exception.reason, "stripe_unavailable")

    def test_ended_trial_gets_its_seat_back_in_the_same_county(self):
        company, owner, trial = self.company_with_trial(started_days_ago=40)
        trials.end_trial(trial, reason="trial_period_over")
        grant = sales.apply_free_days(company, 30, reason="värvning", actor_kind="system")
        self.assertEqual(grant.effect, CouponRedemption.Effect.TEMPORARY_ACCESS)
        self.assertNotEqual(grant.trial.id, trial.id)
        self.assertEqual(grant.trial.org_key, trial.org_key)
        seat = License.objects.get(trial=grant.trial)
        self.assertEqual((seat.base_county, seat.assignee_user_id), ("12", owner.user_id))
        self.assertAlmostEqual(
            (grant.trial.ends_at - timezone.now()).total_seconds(), 30 * 86400, delta=60,
        )


class ReferralRuleTests(ReferralFixture):
    def apply(self, referee, owner, code):
        return referrals.apply_referral(
            referee_company_id=referee.id, referee_user_id=owner.user_id, code=code,
        )

    def test_code_is_stable_and_readable(self):
        company, _, _ = self.company_with_trial()
        code = referrals.code_for(company.id)
        self.assertEqual(code, referrals.code_for(company.id))
        self.assertRegex(code, r"^[ABCDEFGHJKMNPQRSTUVWXYZ2-9]{6}$")
        self.assertEqual(ReferralCode.objects.count(), 1)

    def test_both_get_a_month_and_the_referrer_a_mail(self):
        referrer, _, referrer_trial = self.company_with_trial()
        referee, owner, trial = self.company_with_trial()
        code = referrals.code_for(referrer.id)
        before_referee, before_referrer = trial.ends_at, referrer_trial.ends_at
        row = self.apply(referee, owner, code.lower())
        self.assertEqual(row.status, Referral.Status.REWARDED)
        self.assertEqual(row.reason, "")
        trial.refresh_from_db()
        referrer_trial.refresh_from_db()
        self.assertEqual(trial.ends_at, before_referee + timedelta(days=30))
        self.assertEqual(referrer_trial.ends_at, before_referrer + timedelta(days=30))
        self.assertEqual(trial.referred_by_company_id, referrer.id)
        self.assertEqual(trial.signup_channel, "kollega")
        mail = OutboxMessage.objects.get(category="referral_rewarded")
        self.assertEqual(mail.company_id, referrer.id)
        self.assertIn("Din kollega gick med. Du har fått en gratis månad.", mail.body)
        self.assertTrue(ARABIC.search(mail.body.partition(notifications.SEPARATOR)[2]))
        self.assertEqual(referrals.summary(referrer.id)["rewarded"], 1)

    def test_a_chosen_channel_is_kept(self):
        referrer, _, _ = self.company_with_trial()
        referee, owner, trial = self.company_with_trial()
        Trial.objects.filter(id=trial.id).update(signup_channel="meta")
        self.apply(referee, owner, referrals.code_for(referrer.id))
        trial.refresh_from_db()
        self.assertEqual(trial.signup_channel, "meta")

    def test_unknown_or_blocked_code_records_nothing(self):
        from fleet.models import AccountBlock

        referrer, _, _ = self.company_with_trial()
        referee, owner, _ = self.company_with_trial()
        self.assertIsNone(self.apply(referee, owner, "ZZZZZZ"))
        self.assertIsNone(self.apply(referee, owner, ""))
        code = referrals.code_for(referrer.id)
        accounts.block(
            kind=AccountBlock.Kind.COMPANY, value=str(referrer.id), reason="test",
            actor_user_id=uuid.uuid4(),
        )
        self.assertIsNone(self.apply(referee, owner, code))
        self.assertEqual(Referral.objects.count(), 0)

    def test_archived_referrer_records_nothing(self):
        referrer, _, _ = self.company_with_trial()
        referee, owner, _ = self.company_with_trial()
        code = referrals.code_for(referrer.id)
        CompanyProfile.objects.filter(company_id=referrer.id).update(archived_at=timezone.now())
        self.assertIsNone(self.apply(referee, owner, code))
        self.assertEqual(Referral.objects.count(), 0)

    def test_no_bankid_is_rejected(self):
        referrer, _, referrer_trial = self.company_with_trial()
        referee, owner, trial = self.company_with_trial(pnr_key=False)
        before = trial.ends_at
        row = self.apply(referee, owner, referrals.code_for(referrer.id))
        self.assertEqual((row.status, row.reason), (Referral.Status.REJECTED, "no_bankid"))
        trial.refresh_from_db()
        self.assertEqual(trial.ends_at, before)
        self.assertFalse(OutboxMessage.objects.filter(category="referral_rewarded").exists())

    def test_same_person_is_rejected(self):
        # En person har ett BankID-konto (pnr_key är unik). Samma person i
        # båda bolagen = det nya bolagets konto är också medlem hos värvaren.
        referrer, _, referrer_trial = self.company_with_trial()
        referee, owner, _ = self.company_with_trial()
        CompanyMember.objects.create(
            id=uuid.uuid4(), company_id=referrer.id, user_id=owner.user_id, role="fleet_admin",
            status="active", created_at=timezone.now(),
        )
        before = referrer_trial.ends_at
        row = self.apply(referee, owner, referrals.code_for(referrer.id))
        self.assertEqual((row.status, row.reason), (Referral.Status.REJECTED, "self_referral"))
        referrer_trial.refresh_from_db()
        self.assertEqual(referrer_trial.ends_at, before)

    def test_own_code_is_rejected(self):
        company, owner, _ = self.company_with_trial()
        row = self.apply(company, owner, referrals.code_for(company.id))
        self.assertEqual((row.status, row.reason), (Referral.Status.REJECTED, "self_referral"))

    def test_the_referrer_gets_at_most_ten(self):
        referrer, _, _ = self.company_with_trial()
        for _ in range(referrals.MAX_REWARDS):
            Referral.objects.create(
                referrer_company_id=referrer.id, referee_company_id=uuid.uuid4(),
                status=Referral.Status.REWARDED, rewarded_at=timezone.now(),
            )
        referee, owner, _ = self.company_with_trial()
        row = self.apply(referee, owner, referrals.code_for(referrer.id))
        self.assertEqual((row.status, row.reason), (Referral.Status.REJECTED, "referrer_limit"))

    def test_no_double_reward(self):
        referrer, _, referrer_trial = self.company_with_trial()
        referee, owner, trial = self.company_with_trial()
        code = referrals.code_for(referrer.id)
        first = self.apply(referee, owner, code)
        trial.refresh_from_db()
        referrer_trial.refresh_from_db()
        again = self.apply(referee, owner, code)
        self.assertEqual(first.id, again.id)
        self.assertEqual(Referral.objects.count(), 1)
        self.assertEqual(Trial.objects.get(id=trial.id).ends_at, trial.ends_at)
        self.assertEqual(Trial.objects.get(id=referrer_trial.id).ends_at, referrer_trial.ends_at)
        self.assertEqual(OutboxMessage.objects.filter(category="referral_rewarded").count(), 1)

    def test_a_referee_without_a_trial_is_rejected(self):
        referrer, _, _ = self.company_with_trial()
        referee, owner, trial = self.company_with_trial()
        trials.end_trial(trial, reason="trial_period_over")
        row = self.apply(referee, owner, referrals.code_for(referrer.id))
        self.assertEqual((row.status, row.reason), (Referral.Status.REJECTED, "no_trial"))

    def test_referrer_in_stripe_without_stripe_still_rewards_the_referee(self):
        referrer = self.full_setup()["company"]
        Subscription.objects.filter(company_id=referrer.id).update(stripe_subscription_id="sub_live")
        referee, owner, trial = self.company_with_trial()
        before = trial.ends_at
        row = self.apply(referee, owner, referrals.code_for(referrer.id))
        self.assertEqual(row.status, Referral.Status.REWARDED)
        self.assertEqual(row.reason, "referrer_grant_failed:stripe_unavailable")
        trial.refresh_from_db()
        self.assertEqual(trial.ends_at, before + timedelta(days=30))
        self.assertFalse(OutboxMessage.objects.filter(category="referral_rewarded").exists())


@override_settings(SUPABASE_JWT_SECRET=SECRET)
class ReferralEndpointTests(ReferralFixture):
    def test_owner_gets_code_link_and_count(self):
        company, owner, _ = self.company_with_trial()
        response = Client().get(
            "/api/fleet/referral", headers={"authorization": f"Bearer {jwt(str(owner.user_id))}"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        code = ReferralCode.objects.get(company_id=company.id).code
        self.assertEqual(body["code"], code)
        self.assertEqual(body["link"], f"https://taxitips.se/appen?ref={code}&utm_source=kollega")
        self.assertEqual(body["rewarded"], 0)

    def test_login_required(self):
        self.assertEqual(Client().get("/api/fleet/referral").status_code, 401)


@override_settings(
    BANKID_PROXY_URL="https://bankid-proxy.test", BANKID_PROXY_SECRET="proxy-secret",
    BANKID_PNR_PEPPER="pepper-for-tests", SUPABASE_JWT_SECRET=SECRET,
    SUPABASE_SERVICE_ROLE_KEY="test-service-role",
)
class RegistrationSourceTests(ReferralFixture):
    def setUp(self):
        super().setUp()
        accounts._seen_cache.clear()
        self.client = Client()
        for target, kwargs in (
            ("fleet.auth_admin.create_user", {"side_effect": lambda *a, **k: str(uuid.uuid4())}),
            ("fleet.auth_admin.delete_user", {}),
        ):
            patcher = mock.patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, path, body):
        return self.client.post(path, data=json.dumps(body), content_type="application/json")

    def register(self, pnr="198001011234", **extra):
        fake, _ = proxy(pnr=pnr)
        with mock.patch("fleet.bankid.requests.post", side_effect=fake):
            start = self.post("/api/fleet/bankid/start", {"purpose": "register"})
            ticket = self.post("/api/fleet/bankid/collect", {"orderRef": start.json()["orderRef"]}).json()["ticket"]
        self.n += 1
        return self.post("/api/fleet/bankid/register", {
            "ticket": ticket, "email": f"anna{self.n}@exempeltaxi.se", "password": "hemligt123",
            "contactPhone": f"070-812 34 {self.n:02d}", "companyName": "Annas Taxi", **extra,
        })

    def test_without_code_or_channel(self):
        res = self.register()
        self.assertEqual(res.status_code, 201, res.content)
        trial = Trial.objects.get(company_id=res.json()["companyId"])
        self.assertIsNone(trial.signup_channel)
        self.assertIsNone(trial.referred_by_company_id)
        self.assertEqual(Referral.objects.count(), 0)

    def test_channel_and_detail_are_stored_and_cleaned(self):
        res = self.register(signupChannel="META", signupDetail="  Annons\x00 i\n\tFacebook" + "x" * 400)
        trial = Trial.objects.get(company_id=res.json()["companyId"])
        self.assertEqual(trial.signup_channel, "meta")
        self.assertTrue(trial.signup_detail.startswith("Annons i Facebook"))
        self.assertEqual(len(trial.signup_detail), 300)
        res = self.register(pnr="199002021234", signupChannel="tidning")
        self.assertEqual(res.status_code, 201)
        self.assertIsNone(Trial.objects.get(company_id=res.json()["companyId"]).signup_channel)

    @override_settings(FLEET_REFERRALS_VISIBLE=True)
    def test_with_a_colleagues_code(self):
        referrer, _, referrer_trial = self.company_with_trial()
        code = referrals.code_for(referrer.id)
        res = self.register(referralCode=code)
        self.assertEqual(res.status_code, 201, res.content)
        trial = Trial.objects.get(company_id=res.json()["companyId"])
        self.assertEqual(trial.referred_by_company_id, referrer.id)
        self.assertEqual(trial.signup_channel, "kollega")
        self.assertAlmostEqual(
            (trial.ends_at - trial.started_at).total_seconds(), 60 * 86400, delta=60,
        )
        # Välkomstmejlet säger det nya slutdatumet och bär kundens EGEN kod.
        welcome = OutboxMessage.objects.get(category="trial_started", company_id=trial.company_id)
        self.assertIn(notifications._swedish_day(timezone.localtime(trial.ends_at)), welcome.body)
        self.assertIn(referrals.code_for(trial.company_id), welcome.body)
        self.assertNotIn(code, welcome.body)
        self.assertEqual(Referral.objects.get().status, Referral.Status.REWARDED)

    def test_a_bad_code_never_stops_registration(self):
        res = self.register(referralCode="!!??")
        self.assertEqual(res.status_code, 201, res.content)
        with mock.patch("fleet.referrals._apply", side_effect=RuntimeError("boom")), \
                self.assertLogs("fleet.referrals", level="ERROR"):
            res = self.register(pnr="199002021234", referralCode="ABCDEF")
        self.assertEqual(res.status_code, 201, res.content)


class AdminSourceTests(ReferralFixture):
    def test_followup_rows_show_channel_and_referrer(self):
        from fleet import admin_followup

        referrer, _, _ = self.company_with_trial()
        referee, owner, trial = self.company_with_trial()
        Trial.objects.filter(id=trial.id).update(signup_detail="Kalle på stationen")
        referrals.apply_referral(
            referee_company_id=referee.id, referee_user_id=owner.user_id,
            code=referrals.code_for(referrer.id),
        )
        user = uuid.uuid4()
        with mock.patch("fleet.admin_followup._staff", return_value=mock.Mock(user_id=user)):
            from django.test import RequestFactory

            response = admin_followup.followups(RequestFactory().get("/api/admin/followups"))
        rows = {r["companyId"]: r for r in json.loads(response.content)["followUps"]}
        row = rows[str(referee.id)]
        self.assertEqual(row["signupChannel"], "kollega")
        self.assertEqual(row["signupDetail"], "Kalle på stationen")
        self.assertEqual(row["referredBy"], {"companyId": str(referrer.id), "name": referrer.name})
        self.assertIsNone(rows[str(referrer.id)]["referredBy"])

    def test_inactive_trials_use_app_activity(self):
        from fleet import admin_dashboard

        active, _, active_trial = self.company_with_trial()
        idle, _, idle_trial = self.company_with_trial()
        ClientActivity.objects.create(
            subject_kind="user", subject_id=uuid.uuid4(), company_id=active.id,
            last_seen_at=timezone.now() - timedelta(hours=5),
        )
        ClientActivity.objects.create(
            subject_kind="user", subject_id=uuid.uuid4(), company_id=idle.id,
            last_seen_at=timezone.now() - timedelta(days=4),
        )
        result = admin_dashboard._uppfoljning(
            timezone.now(), set(), {}, {active.id: active_trial, idle.id: idle_trial},
            {active.id: active.name, idle.id: idle.name},
        )
        ids = [r["companyId"] for r in result["inactiveTrials"]["rows"]]
        self.assertEqual(ids, [str(idle.id)])
