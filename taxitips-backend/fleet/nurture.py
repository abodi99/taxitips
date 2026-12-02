"""
Mejlen under provet, så att det inte är tyst mellan välkomstmejlet (dag 0) och
påminnelsen före provslut (fleet_tick, steg 3).

Produktionen 2026-12-02: 16 självregistrerade prov, ingen betalande, och de
flesta slutade öppna appen efter första dagen. Stegen, räknat från
`Trial.started_at` (eller `ends_at` för det sista):

| Steg | Kategori | När | Villkor |
|---|---|---|---|
| Dag 2 | `trial_nudge_missed` | dag 2-4 | appen inte använd på 24 h, och länet hade pushade tips det dygnet |
| Dag 7 | `trial_week` | dag 7-9 | alltid |
| Dag 14 | `trial_check_in` | dag 14-16 | appen inte använd på 5 dygn |
| Slut + 7 | `trial_winback` | slut + 7-9 dygn | provet löpte ut, bolaget betalar inte |

Vilka: prov från appen eller en säljarinbjudan (`self_signup`, `sales_invite`)
-- aldrig kupong- eller säljarprov, aldrig granskningskontona
(`DEVICE_UNLIMITED_EMAILS`), aldrig ett spärrat eller arkiverat bolag, och bara
med en adress att skicka till.

Varje steg går en gång per prov (utkorgens nyckel bär provets id), högst ett av
dem per prov och dygn, och bara dagtid i Sverige. Fönstret är två dygn så att
ett steg som inte fick gå (natt, ett annat mejl samma dygn) går nästa gång
`fleet_tick` körs; ett prov som redan var äldre när stegen infördes får inte
dag 2-mejlet på dag 12.

Använd appen = `ClientActivity.last_seen_at` för något konto eller någon
telefon i bolaget (fleet/client_activity.py).
"""

from __future__ import annotations

import logging
from datetime import time, timedelta

from django.conf import settings
from django.utils import timezone

from fleet import county_tips, notifications
from fleet.models import (
    ClientActivity,
    CompanyProfile,
    OutboxMessage,
    Subscription,
    SubscriptionStatus,
    Trial,
)

log = logging.getLogger(__name__)

SOURCES = (Trial.Source.SELF_SIGNUP, Trial.Source.SALES_INVITE)
WINDOW = timedelta(days=2)
NUDGE_AFTER = timedelta(days=2)
WEEK_AFTER = timedelta(days=7)
CHECK_IN_AFTER = timedelta(days=14)
WINBACK_AFTER = timedelta(days=7)
NUDGE_QUIET = timedelta(hours=24)
CHECK_IN_QUIET = timedelta(days=5)
NUDGE_TIPS = 3
# Svensk tid. Ett mejl klockan tre på natten läses inte, och ser ut som en robot.
SEND_FROM = time(8, 0)
SEND_UNTIL = time(19, 0)


def in_send_hours(now) -> bool:
    local = timezone.localtime(now).time()
    return SEND_FROM <= local < SEND_UNTIL


def _unlimited() -> set[str]:
    return {str(e).strip().lower() for e in (getattr(settings, "DEVICE_UNLIMITED_EMAILS", None) or [])}


def recipient(company_id) -> str:
    """
    Ägarens adress (bolagets e-post, samma som fleet_tick använder), eller tom
    när bolaget inte ska få provmejl: ingen adress, ett granskningskonto,
    spärrat eller arkiverat.
    """
    from billing.models import Company, CompanyMember
    from fleet import accounts

    company = Company.objects.filter(id=company_id).first()
    address = ((company.email if company else "") or "").strip()
    if not address or "@" not in address:
        return ""
    if accounts.company_block(company_id) is not None:
        return ""
    if CompanyProfile.objects.filter(company_id=company_id, archived_at__isnull=False).exists():
        return ""
    review = _unlimited()
    if review:
        owners = CompanyMember.objects.filter(company_id=company_id).values_list("user_id", flat=True)
        emails = {address.lower()} | {
            (accounts.email_for(uid) or "").strip().lower() for uid in owners
        }
        if emails & review:
            return ""
    return address


def _active_since(company_id, since) -> bool:
    return ClientActivity.objects.filter(company_id=company_id, last_seen_at__gte=since).exists()


def _mailed_recently(company_id, now) -> bool:
    return OutboxMessage.objects.filter(
        company_id=company_id, category__in=notifications.NURTURE_CATEGORIES,
        created_at__gte=now - timedelta(hours=24),
    ).exists()


def _already(category: str, company_id, trial) -> bool:
    return OutboxMessage.objects.filter(
        dedupe_key=notifications.dedupe_key(category, company_id, trial.id),
    ).exists()


def _paying(company_id, now) -> bool:
    return Subscription.objects.filter(
        company_id=company_id,
        status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING, SubscriptionStatus.PAST_DUE],
        current_period_end__gt=now,
    ).exists()


def due_step(trial: Trial, now) -> str:
    """Vilket steg provet står i just nu, eller tom sträng."""
    if trial.status == Trial.Status.ACTIVE and trial.started_at:
        age = now - trial.started_at
        for category, after in (
            ("trial_check_in", CHECK_IN_AFTER),
            ("trial_week", WEEK_AFTER),
            ("trial_nudge_missed", NUDGE_AFTER),
        ):
            if after <= age < after + WINDOW:
                return category
        return ""
    if (
        trial.status == Trial.Status.ENDED and trial.ends_at
        and trial.ended_reason == "trial_period_over"
        and WINBACK_AFTER <= now - trial.ends_at < WINBACK_AFTER + WINDOW
    ):
        return "trial_winback"
    return ""


def send_step(trial: Trial, now) -> str:
    """
    Köar provets steg om villkoren håller. Svarar med kategorin som köades,
    eller ett kort skäl till att inget gick ("" = inget steg nu).
    """
    category = due_step(trial, now)
    if not category:
        return ""
    company_id = trial.company_id
    if _already(category, company_id, trial):
        return "already_sent"
    if _mailed_recently(company_id, now):
        return "mailed_today"
    address = recipient(company_id)
    if not address:
        return "no_recipient"

    if category == "trial_nudge_missed":
        if _active_since(company_id, now - NUDGE_QUIET):
            return "active"
        code = county_tips.county_for_trial(trial)
        tips = county_tips.examples(code, since=now - timedelta(hours=24), until=now, limit=NUDGE_TIPS)
        if len(tips) < 2:
            # Ett tomt "du har missat tips" vore osant. Hellre inget mejl.
            return "no_tips"
        notifications.trial_nudge_missed(
            company_id, address, trial, county=county_tips.county_name(code), tips=tips, now=now,
        )
    elif category == "trial_week":
        code = county_tips.county_for_trial(trial)
        since = now - timedelta(days=7)
        shown, sent = county_tips.counts(code, since=since, until=now)
        example = next(iter(county_tips.examples(code, since=since, until=now, limit=1)), None)
        notifications.trial_week(
            company_id, address, trial, county=county_tips.county_name(code) if code else "",
            shown=shown, sent=sent, example=example, now=now,
        )
    elif category == "trial_check_in":
        if _active_since(company_id, now - CHECK_IN_QUIET):
            return "active"
        notifications.trial_check_in(company_id, address, trial)
    elif category == "trial_winback":
        if _paying(company_id, now) or Trial.objects.filter(
            company_id=company_id, status__in=[Trial.Status.PENDING, Trial.Status.ACTIVE],
        ).exists():
            return "came_back"
        notifications.trial_winback(company_id, address, trial)
    return category


def tick(now=None) -> dict:
    """Ett varv: alla prov som kan stå i ett steg. Ett fel stoppar bara det provet."""
    now = now or timezone.now()
    report: dict = {}
    if not in_send_hours(now):
        return {"skipped": "night"}
    latest = now - min(NUDGE_AFTER, WINBACK_AFTER)
    candidates = Trial.objects.filter(source__in=SOURCES).filter(
        status=Trial.Status.ACTIVE, started_at__lte=latest,
        started_at__gte=now - CHECK_IN_AFTER - WINDOW,
    ) | Trial.objects.filter(source__in=SOURCES).filter(
        status=Trial.Status.ENDED, ends_at__lte=now - WINBACK_AFTER,
        ends_at__gte=now - WINBACK_AFTER - WINDOW,
    )
    for trial in candidates.order_by("started_at"):
        try:
            outcome = send_step(trial, now)
        except Exception:
            log.exception("fleet.nurture: steget för provet %s fallerade", trial.id)
            outcome = "error"
        if outcome:
            report[outcome] = report.get(outcome, 0) + 1
    return report
