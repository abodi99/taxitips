"""
Värvning: en kund tipsar en kollega med sin kod, och båda får en gratis månad.

Ägarens beslut 2026-12-02: belöningen ges direkt vid registreringen, till BÅDA,
men bara när den nya kunden har legitimerat sig med BankID. BankID är det enda
som binder en registrering till en verklig person; utan det kan en och samma
person skapa konton med nya e-postadresser och värva sig själv i all oändlighet.

Reglerna, i den ordning de prövas (`apply_referral`):

* **Okänd kod, eller ett bolag som är spärrat eller arkiverat** -> ingenting
  sparas. Registreringen fortsätter som vanligt; en felskriven kod får aldrig
  stoppa en ny kund.
* **Bolaget har redan en värvningsrad** -> ingen ny rad, ingen ny belöning.
* Nekas, med raden kvar som `rejected` och skälet:
  * `no_bankid` -- kontot har ingen BankID-legitimering;
  * `self_referral` -- samma person (samma `pnr_key`) finns bland den värvande
    kundens medlemmar;
  * `referrer_limit` -- den värvande kunden har redan fått `MAX_REWARDS` belöningar;
  * `no_trial` -- den nya kunden fick inget prov (provspärren), så det finns
    inget att förlänga.
* Annars, i en transaktion med kodraden låst (två registreringar samtidigt med
  samma kod räknas mot taket en i taget): den nya kundens prov förlängs med
  `REWARD_DAYS` (`trials.extend_trial`), den värvande kunden får lika många dagar
  genom `sales.apply_free_days` (samma tre fall som en kupong), raden blir
  `rewarded` och den värvande kunden får ett mejl.

Går den värvande kundens dagar inte att ge (Stripe nere för en kund som betalar
i Stripe) behåller den nya kunden sin månad; raden får skälet
`referrer_grant_failed:<orsak>` och personalen ger dagarna för hand.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from fleet import audit
from fleet.models import Referral, ReferralCode, Trial

log = logging.getLogger(__name__)

# Inga tecken som går att förväxla när koden läses upp eller skrivs av: 0/O, 1/I/L.
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6
REWARD_DAYS = 30
MAX_REWARDS = 10
REASON = "värvning"

_NOT_CODE = re.compile(r"[^A-Z0-9]")


def normalize(value) -> str:
    return _NOT_CODE.sub("", str(value or "").strip().upper())[:CODE_LENGTH]


def _new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def code_for(company_id) -> str:
    """Bolagets kod. Skapas första gången; samma kod sedan dess."""
    existing = ReferralCode.objects.filter(company_id=company_id).values_list("code", flat=True).first()
    if existing:
        return existing
    for _ in range(10):
        try:
            with transaction.atomic():
                return ReferralCode.objects.create(company_id=company_id, code=_new_code()).code
        except IntegrityError:
            # Antingen krockade koden (byt kod) eller så skapade en parallell
            # begäran bolagets kod just nu (läs den).
            existing = ReferralCode.objects.filter(company_id=company_id).values_list("code", flat=True).first()
            if existing:
                return existing
    raise RuntimeError("kunde inte skapa en unik värvningskod")


def link(code: str) -> str:
    """Länken kollegan får: appsidan skickar telefonen till rätt butik (taxitips-web/appen.html)."""
    from fleet import continue_link

    return f"{continue_link.site_url()}/appen?ref={code}&utm_source=kollega"


def rewarded_count(company_id) -> int:
    return Referral.objects.filter(
        referrer_company_id=company_id, status=Referral.Status.REWARDED,
    ).count()


def summary(company_id) -> dict:
    code = code_for(company_id)
    return {"code": code, "link": link(code), "rewarded": rewarded_count(company_id)}


def _active_referrer(company_id) -> bool:
    from billing.models import Company
    from fleet import accounts
    from fleet.models import CompanyProfile

    if not Company.objects.filter(id=company_id).exists():
        return False
    if accounts.company_block(company_id) is not None:
        return False
    return not CompanyProfile.objects.filter(company_id=company_id, archived_at__isnull=False).exists()


def _member_pnr_keys(company_id) -> set[str]:
    from billing.models import CompanyMember
    from fleet.models import BankIdIdentity

    users = CompanyMember.objects.filter(company_id=company_id).values_list("user_id", flat=True)
    return set(BankIdIdentity.objects.filter(user_id__in=list(users)).values_list("pnr_key", flat=True))


def _reject(row: Referral, reason: str) -> Referral:
    row.status = Referral.Status.REJECTED
    row.reason = reason
    row.save()
    audit.record(
        "referral_rejected", company_id=row.referee_company_id, actor_kind="system",
        subject_type="referral", subject_id=row.id,
        detail={"reason": reason, "referrer": str(row.referrer_company_id), "code": row.code},
    )
    return row


def apply_referral(*, referee_company_id, referee_user_id, code, now=None) -> Referral | None:
    """
    Prövar koden för ett bolag som just registrerats (provet finns redan).
    Kastar aldrig: ett fel här loggas och registreringen fortsätter.
    """
    try:
        with transaction.atomic():
            return _apply(
                referee_company_id=referee_company_id, referee_user_id=referee_user_id,
                code=code, now=now or timezone.now(),
            )
    except Exception:
        log.exception("fleet.referrals: värvningen kunde inte prövas")
        return None


def _apply(*, referee_company_id, referee_user_id, code, now) -> Referral | None:
    from fleet.models import BankIdIdentity

    code = normalize(code)
    if len(code) != CODE_LENGTH:
        return None
    # Låset: två registreringar med samma kod räknas mot taket en i taget.
    owner = ReferralCode.objects.select_for_update().filter(code=code).first()
    if owner is None or not _active_referrer(owner.company_id):
        return None
    existing = Referral.objects.filter(referee_company_id=referee_company_id).first()
    if existing is not None:
        return existing

    row = Referral(
        referrer_company_id=owner.company_id, referee_company_id=referee_company_id,
        referee_user_id=referee_user_id or None, code=code,
    )
    if str(owner.company_id) == str(referee_company_id):
        return _reject(row, "self_referral")
    identity = BankIdIdentity.objects.filter(user_id=referee_user_id).first() if referee_user_id else None
    if identity is None:
        return _reject(row, "no_bankid")
    if identity.pnr_key in _member_pnr_keys(owner.company_id):
        return _reject(row, "self_referral")
    if rewarded_count(owner.company_id) >= MAX_REWARDS:
        return _reject(row, "referrer_limit")

    from fleet import trials

    trial = trials.active_trial(referee_company_id)
    if trial is None:
        return _reject(row, "no_trial")

    trials.extend_trial(
        referee_company_id, REWARD_DAYS, reason=REASON, actor_user_id=referee_user_id,
        actor_kind="system", now=now,
    )
    Trial.objects.filter(id=trial.id).update(referred_by_company_id=owner.company_id)
    # Kanalen kunden själv valde står kvar; bara en tom blir "kollega".
    Trial.objects.filter(id=trial.id).filter(
        Q(signup_channel__isnull=True) | Q(signup_channel=""),
    ).update(signup_channel=Trial.SignupChannel.KOLLEGA)

    row.status = Referral.Status.REWARDED
    row.rewarded_at = now
    grant = _reward_referrer(owner.company_id, referee_company_id, now)
    if grant is None or isinstance(grant, str):
        row.reason = f"referrer_grant_failed:{grant or 'unknown'}"
    row.save()
    audit.record(
        "referral_rewarded", company_id=referee_company_id, actor_kind="system",
        subject_type="referral", subject_id=row.id,
        detail={"referrer": str(owner.company_id), "code": code, "days": REWARD_DAYS,
                "referrerGrant": row.reason or "ok"},
    )
    if not row.reason:
        _mail_referrer(owner.company_id, row, grant)
    return row


def _reward_referrer(referrer_company_id, referee_company_id, now):
    """`FreeDays` om dagarna gavs, annars skälet som text."""
    from billing.models import Company
    from fleet import sales

    company = Company.objects.filter(id=referrer_company_id).first()
    if company is None:
        return "no_company"
    try:
        with transaction.atomic():
            return sales.apply_free_days(
                company, REWARD_DAYS, reason=REASON, actor_kind="system",
                source_detail={"referee": str(referee_company_id)}, now=now,
            )
    except sales.SalesError as exc:
        log.warning("fleet.referrals: värvarens dagar kunde inte ges: %s", exc.reason)
        return exc.reason


def _mail_referrer(referrer_company_id, row: Referral, grant) -> None:
    from fleet import notifications

    until = None
    detail = getattr(grant, "detail", {}) or {}
    for key in ("accessUntil", "periodEnd", "nextBillingAt"):
        if detail.get(key):
            try:
                until = datetime.fromisoformat(detail[key])
            except ValueError:
                until = None
            break
    notifications.referral_rewarded(referrer_company_id, row, until=until)
