"""
Bekräftelser och påminnelser: aktivering, provslut, prissteg, betalningsfel,
uppsägning.

**Utkorg, inte direktsändning.** Meddelandet skrivs som en rad och skickas av
ett separat steg. Två skäl: en webhook som kommer två gånger får inte skicka
två mejl (`dedupe_key` är unik), och ett utskick som misslyckas ska kunna tas
om utan att flödet som skapade det körs igen.

**Tjänstemeddelanden är inte marknadsföring.** `category` skiljer dem åt, och
avregistrering från marknadsföring tystar aldrig en faktura som misslyckats
(§10). Det är inte en artighet -- ett företag som inte får veta att betalningen
föll förlorar åtkomsten utan förvarning.

**Testutskick går till sandbox.** Utan avsändare -- varken
`FLEET_OUTBOX_SENDER` eller SMTP-uppgifter (fleet/mailer.py) -- skrivs raden
men skickas inte, och statusen blir `pending`. Ingen riktig mottagare kan nås
av misstag från en utvecklingsmiljö.

**Ett misslyckat utskick tas om.** Ett tillfälligt fel (anslutning, 4xx,
inloggning) lämnar raden `pending` med felet, och nästa körning försöker igen i
upp till två dygn. Bara ett permanent fel -- fel adress, avvisat innehåll --
blir `failed` direkt. Förut blev varje fel slutgiltigt, och en kort
SMTP-störning hade kostat kunden påminnelsen om att provet slutar.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from fleet import continue_link
from fleet.models import OutboxMessage

log = logging.getLogger(__name__)

# Tjänstemeddelanden. Ingen av dem får kunna tystas av ett marknadsföringsval.
SERVICE_CATEGORIES = frozenset({
    "activation", "trial_started", "trial_ending", "trial_ended",
    "order_confirmed", "payment_failed", "grace_started", "renewal_reminder",
    "price_step", "cancellation_confirmed", "cancellation_applied",
    "device_blocked", "review_opened", "driver_invite", "member_invite",
    "driver_login_code",
    # Provets mejl (fleet/nurture.py) och värvningens besked (fleet/referrals.py).
    "trial_nudge_missed", "trial_week", "trial_check_in", "trial_winback",
    "referral_rewarded",
})

# Mejlen under och efter provet som fleet/nurture.py skickar. Högst ett av dem
# per prov och dygn.
NURTURE_CATEGORIES = frozenset({
    "trial_nudge_missed", "trial_week", "trial_check_in", "trial_winback",
})


def dedupe_key(category: str, *parts) -> str:
    raw = ":".join([category, *[str(p) for p in parts]])
    return hashlib.sha256(raw.encode()).hexdigest()[:64]


def queue(
    *,
    category: str,
    company_id=None,
    to_address: str = "",
    subject: str = "",
    body: str = "",
    payload: dict | None = None,
    key_parts: tuple = (),
) -> OutboxMessage | None:
    """
    Lägger ett meddelande i utkorgen. Dubbletter tas tyst: samma `dedupe_key`
    betyder att meddelandet redan finns, och det är rätt svar, inte ett fel.
    """
    key = dedupe_key(category, *key_parts)
    existing = OutboxMessage.objects.filter(dedupe_key=key).first()
    if existing is not None:
        return existing
    if not (to_address or "").strip() and company_id:
        # Företagets mejl (betalningsfel, orderbekräftelse, uppsägning, spärrad
        # telefon) köades förut utan mottagare, och avsändaren gav upp dem som
        # permanenta fel: kunden fick aldrig veta att betalningen föll.
        to_address = company_address(company_id)
    return OutboxMessage.objects.create(
        company_id=company_id, category=category, to_address=to_address,
        subject=subject, body=body, payload=payload or {}, dedupe_key=key,
    )


def company_address(company_id) -> str:
    """Faktureringsadressen, annars kontaktens, annars företagets e-post."""
    from billing.models import Company
    from fleet.models import CompanyProfile

    profile = CompanyProfile.objects.filter(company_id=company_id).first()
    for candidate in (
        getattr(profile, "billing_email", ""), getattr(profile, "contact_email", ""),
    ):
        if candidate and "@" in candidate:
            return candidate.strip()
    company = Company.objects.filter(id=company_id).first()
    return ((company.email if company else "") or "").strip()


def send_pending(limit: int = 50, sender=None) -> dict:
    """
    Skickar det som ligger i utkorgen.

    Utan konfigurerad sändare skickas ingenting och raderna ligger kvar som
    `pending`. Det är avsiktligt: en utvecklingsmiljö ska inte kunna nå en
    riktig kund.
    """
    sender = sender or _configured_sender()
    if sender is None:
        return {"sent": 0, "skipped": "no_sender"}

    sent = failed = retry = 0
    now = timezone.now()
    # Gamla rader skickas aldrig. Utkorgen fylldes i månader utan avsändare,
    # och när SMTP slogs på hade den första körningen annars mejlat "provet
    # har startat" till bolag vars prov tog slut för länge sedan.
    stale = OutboxMessage.objects.filter(
        status=OutboxMessage.Status.PENDING, created_at__lt=now - STALE_AFTER
    ).update(status=OutboxMessage.Status.FAILED, error="stale: för gammalt för att skicka")
    rows = OutboxMessage.objects.filter(status=OutboxMessage.Status.PENDING).order_by(
        "created_at"
    )[:limit]
    suppressed = 0
    for row in rows:
        outcome = deliver(row, sender=sender, now=now)
        if outcome == "sent":
            sent += 1
        elif outcome == "failed":
            failed += 1
        elif outcome == "suppressed":
            suppressed += 1
        else:
            retry += 1
    report = {"sent": sent, "failed": failed, "retry": retry, "stale": stale}
    if suppressed:
        report["suppressed"] = suppressed
    return report


# Marknadsföring ur CRM (fleet/outreach.py). Allt annat i utkorgen är
# tjänstemeddelanden och går alltid fram.
MARKETING_PREFIX = "outreach_"


def is_marketing(category: str) -> bool:
    return (category or "").startswith(MARKETING_PREFIX) and category not in SERVICE_CATEGORIES


def deliver(row, *, sender=None, now=None) -> str:
    """
    Skickar en rad och skriver utfallet: "sent", "failed", "retry" eller
    "suppressed".

    Säljmejl kontrolleras mot spärrlistan här, i sändögonblicket: en mottagare
    som avregistrerade sig efter att raden köades får inte mejlet ändå.
    """
    sender = sender or _configured_sender()
    if sender is None:
        return "retry"
    now = now or timezone.now()
    marketing = is_marketing(row.category)
    if marketing:
        from fleet import outreach

        if outreach.is_suppressed(row.to_address):
            OutboxMessage.objects.filter(id=row.id).update(
                status=OutboxMessage.Status.SUPPRESSED, error="mottagaren är spärrad",
            )
            return "suppressed"

    from fleet.mailer import PermanentMailError

    try:
        sender(row)
    except Exception as exc:
        permanent = isinstance(exc, PermanentMailError) or (
            row.created_at and now - row.created_at > RETRY_WINDOW
        )
        if not permanent:
            OutboxMessage.objects.filter(id=row.id).update(error=str(exc)[:500])
            return "retry"
        OutboxMessage.objects.filter(id=row.id).update(
            status=OutboxMessage.Status.FAILED, error=str(exc)[:500]
        )
        if marketing:
            from fleet import outreach

            outreach.on_failed(row, exc)
        return "failed"
    OutboxMessage.objects.filter(id=row.id).update(
        status=OutboxMessage.Status.SENT, sent_at=timezone.now(), error=""
    )
    if marketing:
        from fleet import outreach

        outreach.on_sent(row)
    return "sent"


RETRY_WINDOW = timedelta(days=2)
STALE_AFTER = timedelta(days=3)


def _configured_sender():
    path = getattr(settings, "FLEET_OUTBOX_SENDER", "") or ""
    if not path:
        from fleet import mailer

        return mailer.send if mailer.configured() else None
    module_name, _, attr = path.rpartition(".")
    try:
        module = __import__(module_name, fromlist=[attr])
        return getattr(module, attr)
    except Exception as exc:  # pragma: no cover - konfigurationsfel
        log.warning("fleet.notifications: kan inte ladda sändaren %s: %s", path, exc)
        return None


# --- Färdiga meddelanden --------------------------------------------------


def _money(ore: int) -> str:
    return f"{ore // 100:,}".replace(",", " ") + f",{ore % 100:02d} kr"


def portal_url(anchor: str = "") -> str:
    base = (getattr(settings, "FLEET_PORTAL_URL", "") or "https://taxitips.se/portal").rstrip("/")
    return f"{base}#{anchor}" if anchor else base


def trial_offer(company_id, trial) -> dict | None:
    """
    Vad det kostar att fortsätta med provets platser -- provbilar och
    kontoplatser från appen (fleet/trials.py: `continue_offer`, samma uträkning
    som kortet i portalen och offerten). None om det inte går att räkna: då
    skickas mejlet utan pris hellre än med fel pris.
    """
    from fleet import trials

    return trials.continue_offer(company_id, trial)


def _county_name(code: str) -> str:
    from core.areas import COUNTIES

    return dict(COUNTIES).get(str(code), str(code))


def _offer_items(offer: dict) -> str:
    """"era 2 bilar (ABC123, DEF456)" / "er plats (Skåne län)"."""
    plates = list(offer.get("plates") or [])
    counties = [_county_name(c) for c in offer.get("counties") or []]
    n = offer["count"]
    if plates and not counties:
        return f"era {n} {'plats' if n == 1 else 'platser'} ({', '.join(plates)})"
    what = "er plats" if n == 1 else f"era {n} platser"
    return f"{what} ({', '.join(plates + counties)})"


def _offer_lines(offer: dict | None) -> str:
    if not offer:
        return (
            "Vill ni fortsätta bekräftar ni platserna och sparar kort i kundportalen. "
            "Första månadsbeloppet dras när provet tar slut:\n"
        )
    return (
        f"Vill ni fortsätta med {_offer_items(offer)}? Det kostar "
        f"{_money(offer['monthly_ore'])} i månaden exkl. moms "
        f"({_money(offer['monthly_total_ore'])} inkl. moms). Ni sparar kort i "
        "kundportalen; första dragningen sker när provet tar slut, sedan automatiskt "
        "varje månad tills ni säger upp.\n"
    )


_SIGNATURE = (
    "\nFrågor? Svara på det här mejlet eller chatta med oss i appen "
    "(Inställningar -> Chatta med support).\n\nHälsningar\nTaxiTips"
)


_SHORT_SIGNATURE = "\nFrågor? Svara på mejlet.\n\nTaxi Tips"

_WEEKDAYS = ("måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag")
_MONTHS = (
    "januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti",
    "september", "oktober", "november", "december",
)


def _swedish_day(when) -> str:
    """"fredag 14 november": en dag man känner igen, inte 2026-11-14."""
    return f"{_WEEKDAYS[when.weekday()]} {when.day} {_MONTHS[when.month - 1]}"


def _short_price(offer: dict | None) -> str:
    """"399 kr/mån (exkl. moms)". Tom när priset inte gick att räkna: hellre inget pris än fel."""
    if not offer or not offer.get("monthly_ore"):
        return ""
    ore = int(offer["monthly_ore"])
    amount = f"{ore // 100:,}".replace(",", " ") if ore % 100 == 0 else _money(ore).removesuffix(" kr")
    return f"{amount} kr/mån (exkl. moms)"


def _full_price(offer: dict | None) -> str:
    """"399 kr/mån exkl. moms (498,75 kr inkl. moms)". Tom utan pris."""
    if not offer or not offer.get("monthly_ore"):
        return ""
    text = _short_price(offer).replace(" (exkl. moms)", " exkl. moms")
    total = int(offer.get("monthly_total_ore") or 0)
    if total and total != int(offer["monthly_ore"]):
        text += f" ({_money(total)} inkl. moms)"
    return text


def _payment_facts() -> str:
    """
    Det kunden behöver veta om betalningen, i tre korta rader under länken --
    så att mejlet räcker för att betala utan att leta. Betalsätten är
    inställningen FLEET_PAYMENT_METHODS_TEXT (det som är påslaget i Stripe).
    """
    methods = (getattr(settings, "FLEET_PAYMENT_METHODS_TEXT", "") or "kort").strip()
    return (
        f"- Betala med {methods}.\n"
        "- Dras varje månad. Säg upp när du vill.\n"
    )


# --- Provets mejl: svenska först, sedan arabiska ----------------------------
#
# Ägarens beslut 2026-12-02: de flesta som provar kör bilen själva, och många
# läser hellre arabiska än svenska. Varje mejl är därför kort svenska, en
# avskiljare och samma sak på arabiska (texterna i fleet/mail_texts_ar.py, så
# att de kan granskas för sig). Samma regel som säljmejlen: få ord, korta
# meningar, inga facktermer (testerna mäter LIX på den svenska delen).

SEPARATOR = "\n\n" + "_" * 24 + "\n\n"
_SIGN_OFF = "\n\nTaxi Tips"


def bilingual(swedish: str, arabic: str) -> str:
    return swedish.strip() + SEPARATOR + arabic.strip() + _SIGN_OFF


def swedish_part(body: str) -> str:
    """Den svenska delen av ett tvåspråkigt mejl (för testerna och adminens förhandsvisning)."""
    return (body or "").partition(SEPARATOR)[0]


def _referral_lines(company_id) -> tuple[str, str]:
    """Värvningsraden på svenska och arabiska. Tomma om koden inte går att ta fram,
    eller om FLEET_REFERRALS_VISIBLE är av (appen saknar ännu fältet för koden)."""
    from django.conf import settings

    from fleet import mail_texts_ar, referrals

    if not getattr(settings, "FLEET_REFERRALS_VISIBLE", False):
        return "", ""

    try:
        code = referrals.code_for(company_id)
    except Exception:
        log.exception("fleet.notifications: värvningskoden saknas")
        return "", ""
    link = referrals.link(code)
    swedish = (
        "Tipsa en kollega.\n"
        f"Din kod: {code}\n"
        "När kollegan börjar får ni en gratis månad var.\n"
        f"{link}"
    )
    return swedish, mail_texts_ar.referral(code, link)


def trial_started(company_id, to_address: str, trial) -> OutboxMessage | None:
    """
    Välkomstmejlet. Till den som kör själv: tre steg, när provet slutar, en
    personlig länk till priset (fleet/continue_link.py, ingen inloggning) och
    värvningskoden. Inbjudan av förare och portalen står inte här längre --
    det gör de som har förare redan i appen och portalen.
    """
    from fleet import mail_texts_ar

    ends = timezone.localtime(trial.ends_at) if trial.ends_at else None
    free_sv = f"Det är gratis till {_swedish_day(ends)}." if ends else "Det är gratis i 30 dagar."
    until_ar = mail_texts_ar.date(ends) if ends else ""
    link = continue_link.url(company_id)
    ref_sv, ref_ar = _referral_lines(company_id)
    swedish = (
        "Hej!\n\n"
        f"Ditt prov har startat. {free_sv}\n\n"
        "Så gör du:\n"
        "1. Öppna appen.\n"
        "2. Välj ditt län.\n"
        "3. Kör. Appen säger till när folk behöver taxi.\n\n"
        "Vill du fortsätta efter provet? Här ser du priset:\n"
        f"{link}\n\n"
        + (f"{ref_sv}\n\n" if ref_sv else "")
        + "Frågor? Svara på mejlet."
    )
    arabic = mail_texts_ar.trial_started(until=until_ar, link=link, referral_text=ref_ar)
    return queue(
        category="trial_started", company_id=company_id, to_address=to_address,
        subject="Välkommen – provperioden har startat",
        body=bilingual(swedish, arabic),
        key_parts=(company_id, trial.id),
    )


def _when(at, now=None) -> str:
    """"i dag 14:05" / "i går 21:10" / "i tisdags 08:30", svensk tid."""
    from fleet import outreach

    now = timezone.localtime(now or timezone.now())
    local = timezone.localtime(at)
    return f"{outreach.day_word(local.date(), now.date())} {local:%H:%M}"


def trial_nudge_missed(company_id, to_address: str, trial, *, county: str, tips: list[dict], now=None):
    """Dag 2, för den som inte öppnat appen på ett dygn: riktiga tips han missade."""
    from fleet import mail_texts_ar

    lines = "\n".join(f"- {_when(t['at'], now)}: {t['title']}" for t in tips)
    swedish = (
        "Hej!\n\n"
        f"Du har missat tips i {county} det senaste dygnet:\n\n"
        f"{lines}\n\n"
        "Öppna appen. Då ser du nästa tips.\n\n"
        "Frågor? Svara på mejlet."
    )
    return queue(
        category="trial_nudge_missed", company_id=company_id, to_address=to_address,
        subject="Du har missat tips",
        body=bilingual(swedish, mail_texts_ar.trial_nudge_missed(county=county)),
        payload={"trialId": str(trial.id), "tips": len(tips)},
        key_parts=(company_id, trial.id),
    )


def trial_week(company_id, to_address: str, trial, *, county: str, shown: int, sent: int,
               example: dict | None, now=None):
    """Dag 7: vad som hände i länet den första veckan, ett exempel och värvningskoden."""
    from fleet import mail_texts_ar

    if county:
        numbers = (
            f"I {county} kom {shown} tips den här veckan.\n"
            f"Appen skickade {sent} av dem som notis."
        )
        if example:
            numbers += f"\n\nEtt exempel, {_when(example['at'], now)}:\n{example['title']}"
    else:
        numbers = "Välj ditt län i appen. Då får du tips."
    ref_sv, ref_ar = _referral_lines(company_id)
    swedish = (
        "Hej!\n\n"
        "Din första vecka är klar.\n\n"
        f"{numbers}\n\n"
        + (f"{ref_sv}\n\n" if ref_sv else "")
        + "Frågor? Svara på mejlet."
    )
    arabic = mail_texts_ar.trial_week(county=county, shown=shown, sent=sent, referral_text=ref_ar)
    return queue(
        category="trial_week", company_id=company_id, to_address=to_address,
        subject="Din första vecka med Taxi Tips",
        body=bilingual(swedish, arabic),
        payload={"trialId": str(trial.id), "shown": shown, "sent": sent},
        key_parts=(company_id, trial.id),
    )


def support_phone() -> str:
    return (
        getattr(settings, "SUPPORT_PHONE", "") or getattr(settings, "OUTREACH_SENDER_PHONE", "") or ""
    ).strip()


def trial_check_in(company_id, to_address: str, trial):
    """Dag 14, för den som inte använt appen på fem dygn: fungerar den?"""
    from fleet import mail_texts_ar

    phone = support_phone()
    swedish = (
        "Hej!\n\n"
        "Fungerar appen för dig?\n\n"
        + (f"Svara på mejlet eller ring oss:\n{phone}\n" if phone else "Svara på mejlet.\n")
        + "Vi hjälper dig gärna."
    )
    return queue(
        category="trial_check_in", company_id=company_id, to_address=to_address,
        subject="Fungerar appen för dig?",
        body=bilingual(swedish, mail_texts_ar.trial_check_in(phone=phone)),
        payload={"trialId": str(trial.id)},
        key_parts=(company_id, trial.id),
    )


def trial_winback(company_id, to_address: str, trial):
    """En vecka efter ett prov som tog slut utan betalning. En gång, ny länk."""
    from fleet import mail_texts_ar

    link = continue_link.url(company_id)
    swedish = (
        "Hej!\n\n"
        "Ditt prov tog slut för en vecka sedan.\n\n"
        "Vill du ha tipsen igen? Här ser du priset och kan börja:\n"
        f"{link}\n\n"
        "Länken gäller i 30 dagar.\n\n"
        "Frågor? Svara på mejlet."
    )
    return queue(
        category="trial_winback", company_id=company_id, to_address=to_address,
        subject="Vill du ha tipsen igen?",
        body=bilingual(swedish, mail_texts_ar.trial_winback(link=link)),
        payload={"trialId": str(trial.id)},
        key_parts=(company_id, trial.id),
    )


def referral_rewarded(company_id, referral, *, until=None):
    """Till den som värvade: kollegan gick med, en gratis månad (fleet/referrals.py)."""
    from fleet import mail_texts_ar

    local = timezone.localtime(until) if until else None
    swedish = (
        "Hej!\n\n"
        "Din kollega gick med. Du har fått en gratis månad.\n"
        + (f"Det är gratis för dig till {_swedish_day(local)}.\n" if local else "")
        + "\nTack!"
    )
    arabic = mail_texts_ar.referral_rewarded(until=mail_texts_ar.date(local) if local else "")
    return queue(
        category="referral_rewarded", company_id=company_id,
        to_address=company_address(company_id) or "",
        subject="Din kollega gick med",
        body=bilingual(swedish, arabic),
        payload={"referralId": str(referral.id)},
        key_parts=(referral.id,),
    )


def _continue_sms(company_id, trial, stage: str, text: str, link: str) -> bool:
    """
    Samma länk som mejlet som SMS, för den som har ett svenskt mobilnummer
    på profilen. Avstängt utan 46elks-nycklar (fleet/sms.py). Cachenyckeln
    (bolag + prov + steg) hindrar att en omkörd fleet_tick eller ett nytt
    försök skickar samma SMS två gånger; misslyckas utskicket släpps nyckeln
    så att nästa körning får försöka igen. SMS-fel fäller aldrig mejlet.
    """
    from django.core.cache import cache

    from fleet import signup_checks, sms
    from fleet.models import CompanyProfile

    try:
        if not sms.configured():
            return False
        profile = CompanyProfile.objects.filter(company_id=company_id).first()
        phone = signup_checks.normalize_phone(getattr(profile, "contact_phone", ""))
        if not phone:
            return False
        key = f"fleet:sms:{dedupe_key('continue_sms', company_id, trial.id, stage, _ends_key(trial))}"
        if not cache.add(key, 1, 60 * 24 * 3600):
            return False
        if sms.send(phone, f"{text} {link}"):
            return True
        cache.delete(key)
    except Exception:
        log.exception("fleet.notifications: SMS-påminnelsen fallerade")
    return False


def _sms_text(what: str, price: str) -> str:
    """"Taxi Tips: Provet slutar i morgon. Fortsätt för 399 kr/mån exkl. moms:"."""
    price = price.replace(" (exkl. moms)", " exkl. moms")
    return f"Taxi Tips: {what} " + (f"Fortsätt för {price}:" if price else "Fortsätt här:")


def _ends_key(trial) -> str:
    return f"{trial.ends_at:%Y%m%d}" if trial.ends_at else ""


def _legacy_reminder(company_id, trial, stage: str) -> OutboxMessage | None:
    """
    En påminnelse köad med den gamla nyckeln (utan slutdatum, före 2026-11-22)
    för SAMMA slut. Utan den kollen hade varje prov nära sitt slut fått samma
    påminnelse en gång till dagen nyckeln byttes. En gammal rad som köades
    långt före det nuvarande slutet gällde ett tidigare slutdatum (provet har
    förlängts) och stoppar inget.
    """
    row = OutboxMessage.objects.filter(
        dedupe_key=dedupe_key("trial_ending", company_id, trial.id, stage)
    ).first()
    if row is None or not trial.ends_at:
        return None
    return row if row.created_at > trial.ends_at - timedelta(days=8) else None


def trial_ending(company_id, to_address: str, trial, *, stage: str = "3d") -> OutboxMessage | None:
    """
    Påminnelse före provslut: `3d` / `1d`, samt `card_missing*` när kort saknas.
    """
    offer = trial_offer(company_id, trial)
    # En personlig länk som går rakt till betalsidan utan inloggning
    # (fleet/continue_link.py). Biljetten ligger i fragmentet efter #.
    link = continue_link.url(company_id)
    # Svensk tid: ett prov som slutar 00:30 svensk tid slutar inte "i går" i UTC.
    ends = timezone.localtime(trial.ends_at)
    last_day = stage.endswith("1d")
    # Så kort det går (ägarbeslut 2026-11-10): många läser inte mycket
    # svenska, och en säljare ringer ändå upp. Ett mejl = när provet slutar,
    # vad det kostar, en länk. Inget om vad som ingår -- det har de sett i appen.
    day = "i morgon" if last_day else _swedish_day(ends)
    price = _short_price(offer)
    if stage.startswith("card_missing"):
        # Spara kortet nu, första dragningen på slutdagen (2026-11-22). Allt
        # som behövs på ett ställe: när, vad det kostar (med och utan moms),
        # länken, hur man betalar och hur man säger upp.
        full = _full_price(offer)
        first = f"{ends.day} {_MONTHS[ends.month - 1]}"
        methods = (getattr(settings, "FLEET_PAYMENT_METHODS_TEXT", "") or "kort").strip()
        subject = f"Provet slutar {day} – spara kortet så fortsätter tipsen"
        body = (
            "Hej!\n\n"
            f"Provet slutar {day}.\n\n"
            "Spara kortet så fortsätter tipsen:\n"
            f"{link}\n\n"
            f"- Inget dras förrän {first}."
            + (f" Sedan {full}." if full else "")
            + "\n"
            f"- Betala med {methods}.\n"
            "- Säg upp när du vill.\n"
            "- Gör du inget stängs tipsen. Inget dras.\n"
            + _SHORT_SIGNATURE
        )
    else:
        # Kortet är redan sparat: ingenting att göra, bara ett besked.
        subject = f"Provet slutar {day} – du fortsätter automatiskt"
        body = (
            "Hej!\n\n"
            f"Provet slutar {day}. Du har sparat kort, så tipsen fortsätter.\n\n"
            + (f"Vi drar {price} då.\n\n" if price else "")
            + f"Vill du se eller ändra? {link}\n"
            + _SHORT_SIGNATURE
        )
    # Mejlets dubblettnyckel är det hållbara skyddet mot dubbla SMS: cachen
    # kan vara processlokal, och fleet_tick körs varje timme. Slutdatumet ingår
    # i nyckeln: ett förlängt prov får sina påminnelser igen före det nya slutet.
    key_parts = (company_id, trial.id, stage, _ends_key(trial))
    legacy = _legacy_reminder(company_id, trial, stage)
    if legacy is not None:
        return legacy
    fresh = not OutboxMessage.objects.filter(
        dedupe_key=dedupe_key("trial_ending", *key_parts)
    ).exists()
    row = queue(
        category="trial_ending", company_id=company_id, to_address=to_address,
        subject=subject,
        body=body,
        payload={"stage": stage, "offer": offer or {}},
        key_parts=key_parts,
    )
    # Bara sista dygnet för den som inte sparat kort: med sparat kort ("1d")
    # fortsätter abonnemanget av sig självt, och "Fortsätt här" vore missvisande.
    # Sms en vecka före och sista dygnet, bara till den som inte sparat kort.
    if fresh and stage in ("card_missing", "card_missing_1d"):
        first = f"{ends.day} {_MONTHS[ends.month - 1]}"
        what = "Provet slutar i morgon." if stage == "card_missing_1d" else f"Provet slutar {first}."
        _continue_sms(
            company_id, trial, "1d" if stage == "card_missing_1d" else "7d",
            f"Taxi Tips: {what} Spara kortet så fortsätter tipsen. Inget dras förrän {first}:",
            link,
        )
    return row


def trial_ended(company_id, to_address: str, trial) -> OutboxMessage | None:
    """Provet löpte ut utan kort/commit. Dörren står öppen: samma länk, och priset."""
    offer = trial_offer(company_id, trial)
    link = continue_link.url(company_id)
    price = _short_price(offer)
    fresh = not OutboxMessage.objects.filter(
        dedupe_key=dedupe_key("trial_ended", company_id, trial.id)
    ).exists()
    if fresh:
        _continue_sms(company_id, trial, "ended", _sms_text("Provet är slut.", price), link)
    full = _full_price(offer)
    return queue(
        category="trial_ended", company_id=company_id, to_address=to_address,
        subject="Provet är slut",
        body=(
            "Hej!\n\n"
            "Provet är slut. Inget har dragits.\n\n"
            + (f"Fortsätt för {full}:\n" if full else "Fortsätt här:\n")
            + f"{link}\n\n"
            + _payment_facts()
            + _SHORT_SIGNATURE
        ),
        payload={"offer": offer or {}},
        key_parts=(company_id, trial.id),
    )


def order_confirmed(order) -> OutboxMessage | None:
    return queue(
        category="order_confirmed", company_id=order.company_id,
        subject="Beställningen är bekräftad",
        body=(
            f"Att betala nu: {_money(order.total_now_ore)} inkl. moms. "
            f"Nästa period: {_money(order.next_period_total_ore)} inkl. moms."
        ),
        payload={"orderId": str(order.id), "kind": order.kind},
        key_parts=(order.id,),
    )


def payment_failed(subscription, *, grace_until=None) -> OutboxMessage | None:
    body = "Betalningen gick inte igenom. Uppdatera betalmetoden."
    if grace_until:
        body += f" Åtkomsten gäller till {grace_until:%Y-%m-%d %H:%M}."
    else:
        body += " Ingen betalningsfrist gäller för den här betalningen."
    return queue(
        category="payment_failed", company_id=subscription.company_id,
        subject="Betalningen misslyckades", body=body,
        key_parts=(subscription.company_id, subscription.current_period_end),
    )


def cancellation_confirmed(company_id, effective_at) -> OutboxMessage | None:
    return queue(
        category="cancellation_confirmed", company_id=company_id,
        subject="Uppsägningen är registrerad",
        body=(
            f"Abonnemanget avslutas {effective_at:%Y-%m-%d}. Fram till dess "
            "fungerar allt som vanligt. Du kan ångra uppsägningen fram till det "
            "datumet."
        ),
        key_parts=(company_id, effective_at),
    )


def login_email_changed(company_id, old_address: str, new_address: str) -> OutboxMessage | None:
    """Till den GAMLA adressen: någon bytte inloggningen med BankID (fleet/registration.py)."""
    return queue(
        category="login_email_changed", company_id=company_id, to_address=old_address,
        subject="Din inloggning till TaxiTips har ändrats",
        body=(
            "Hej!\n\n"
            f"Inloggningen till ditt TaxiTips-konto är nu {new_address}. Ändringen "
            "gjordes efter legitimering med ditt BankID.\n\n"
            "Var det inte du? Svara på det här mejlet eller skriv till oss i appens chatt.\n"
            + _SIGNATURE
        ),
        key_parts=(company_id, old_address, new_address),
    )


def device_blocked(company_id, approval) -> OutboxMessage | None:
    return queue(
        category="device_blocked", company_id=company_id,
        subject="En telefon har spärrats",
        body="Telefonen kan inte längre se tips eller ta bilen i anspråk.",
        payload={"approvalId": str(approval.id)},
        key_parts=(approval.id,),
    )


def driver_invite(invite, *, company_name: str, plate: str, link: str = "") -> OutboxMessage | None:
    """
    Förarens inbjudan (fleet/driver_invites.py). Enkel svenska, tre steg:
    föraren kan vara ny i Sverige och har aldrig sett appen.

    Föraren väljer ett lösenord via länken och loggar sedan in i appen med
    e-post och lösenord, som ägare och kontor gör. Utan länk (Supabase Auth
    svarade inte) hänvisar mejlet till "Glömt lösenord?" i appen, som ger en
    likadan länk. Varje utskick får en egen rad (`send_count` i nyckeln):
    "Skicka igen" ger ett nytt mejl med en ny länk.
    """
    who = company_name or "Ditt taxibolag"
    car = f" för bilen {plate}" if plate else ""
    if link:
        step_one = f"1. Välj ett lösenord här:\n{link}\n"
    else:
        step_one = (
            "1. Öppna appen, tryck \"Logga in\" och sedan \"Glömt lösenord?\". "
            f"Skriv {invite.email} så får du en länk där du väljer lösenord.\n"
        )
    return queue(
        category="driver_invite", company_id=invite.company_id, to_address=invite.email,
        subject=f"{who} bjuder in dig till Taxi Tips",
        body=(
            "Hej!\n\n"
            f"{who} har bjudit in dig till Taxi Tips{car}. "
            "Taxi Tips visar var det finns folk som behöver taxi just nu.\n\n"
            "Så kommer du igång:\n"
            + step_one
            + "2. Hämta appen Taxi Tips i App Store eller Google Play.\n"
            f"3. Öppna appen, tryck \"Logga in\" och skriv {invite.email} och ditt lösenord.\n\n"
            "Platsen och länet har din chef redan valt.\n\n"
            "Länken fungerar en gång och inbjudan gäller i sju dagar. Har länken gått ut: "
            "tryck \"Glömt lösenord?\" i appen. Väntade du dig inte det här mejlet kan du "
            "strunta i det.\n"
            + _SIGNATURE
        ),
        payload={
            "inviteId": str(invite.id), "kind": "driver_invite",
            **({"button": {"url": link, "label": "Välj lösenord"}} if link else {}),
        },
        key_parts=(invite.id, invite.send_count),
    )


def membership_invite(
    license, *, email: str, company_name: str, counties: list[str], link: str = "", send_no: int = 1,
) -> OutboxMessage | None:
    """
    Någon har fått en plats (fleet/membership.py: `send_invite`). Samma tre
    steg som förarinbjudan: välj lösenord via länken, hämta appen, logga in med
    e-post och lösenord -- då binds platsen till kontot (`claim_for_email`).

    Mejlet går till en förare: **inga priser och inga köplänkar** (§9c). Varje
    utskick får en egen rad (`send_no` i nyckeln): "Skicka igen" ger ett nytt
    mejl med en ny länk.
    """
    who = company_name or "Ditt taxibolag"
    names = [_county_name(c) for c in counties]
    area = f" i {', '.join(names)}" if names else ""
    if link:
        step_one = f"1. Välj ett lösenord här:\n{link}\n"
    else:
        step_one = (
            "1. Öppna appen, tryck \"Logga in\" och sedan \"Glömt lösenord?\". "
            f"Skriv {email} så får du en länk där du väljer lösenord.\n"
        )
    return queue(
        category="membership_invite", company_id=license.company_id, to_address=email,
        subject=f"{who} har gett dig en plats i Taxi Tips",
        body=(
            "Hej!\n\n"
            f"{who} har gett dig en plats i Taxi Tips{area}. "
            "Taxi Tips visar var det finns folk som behöver taxi just nu.\n\n"
            "Så kommer du igång:\n"
            + step_one
            + "2. Hämta appen Taxi Tips i App Store eller Google Play.\n"
            f"3. Öppna appen, tryck \"Logga in\" och skriv {email} och ditt lösenord. "
            "Platsen finns på ditt konto när du loggat in.\n\n"
            "Har du redan ett lösenord kan du hoppa över steg 1. Länken fungerar en gång; "
            "har den gått ut: tryck \"Glömt lösenord?\" i appen. Väntade du dig inte "
            "det här mejlet kan du strunta i det.\n"
            + _SIGNATURE
        ),
        payload={
            "licenseId": str(license.id), "kind": "membership_invite",
            **({"button": {"url": link, "label": "Välj lösenord"}} if link else {}),
        },
        key_parts=(license.id, email, send_no),
    )


def driver_login_code(*, email: str, code: str, row_id, company_name: str = "", plate: str = "") -> OutboxMessage | None:
    """Förarens inloggningskod (fleet/driver_login.py). Kort: föraren väntar i appen."""
    car = f" för {plate}" if plate else ""
    who = f" hos {company_name}" if company_name else ""
    return queue(
        category="driver_login_code", to_address=email,
        subject=f"Din kod till Taxi Tips: {code}",
        body=(
            f"Skriv den här koden i appen för att logga in som förare{who}{car}:\n\n"
            f"{code}\n\n"
            "Koden gäller i tio minuter och fungerar en gång. Bad du inte om en kod? "
            "Då kan du strunta i mejlet – ingen kan logga in utan den.\n"
            + _SIGNATURE
        ),
        payload={"kind": "driver_login_code", "code": code, "preheader": f"Din kod: {code}"},
        key_parts=(row_id,),
    )


def send_now(row: OutboxMessage | None) -> bool:
    """
    Skickar en rad direkt i stället för vid nästa körning. Misslyckas det
    ligger raden kvar som `pending` och tas av den vanliga körningen.
    """
    if row is None or row.status != OutboxMessage.Status.PENDING:
        return False
    sender = _configured_sender()
    if sender is None:
        return False
    try:
        sender(row)
    except Exception as exc:  # noqa: BLE001 -- den vanliga körningen tar om den
        log.warning("send_now %s: %s", row.category, exc)
        OutboxMessage.objects.filter(id=row.id).update(error=str(exc)[:500])
        return False
    OutboxMessage.objects.filter(id=row.id).update(
        status=OutboxMessage.Status.SENT, sent_at=timezone.now(), error=""
    )
    return True


MEMBER_ROLE_TEXT = {
    "company_owner": "som ägare",
    "fleet_admin": "för att sköta platser och förare",
    "finance": "för att sköta betalning och fakturor",
}


def member_invite(invite, *, link: str, company_name: str, inviter: str = "", send_no: int = 1) -> OutboxMessage | None:
    """
    Inbjudan till kundportalen (fleet/sales.py:invite_owner): ägaren eller
    Taxi Tips lägger till en inloggning i företaget.

    Länken loggar in direkt; portalen knyter kontot till företaget och ber om
    ett lösenord. `send_no` i nyckeln: en ny inbjudan är ett nytt mejl.
    """
    company = company_name or "ert taxibolag"
    who = inviter or "Taxi Tips"
    role = MEMBER_ROLE_TEXT.get(invite.role, "")
    return queue(
        category="member_invite", company_id=invite.company_id, to_address=invite.email,
        subject=f"Du är inbjuden till {company} i Taxi Tips",
        body=(
            "Hej!\n\n"
            f"{who} har bjudit in dig till {company} i Taxi Tips{(' ' + role) if role else ''}.\n\n"
            "Logga in här – du får välja ett lösenord direkt:\n"
            f"{link}\n\n"
            "Du kommer till kundportalen på taxitips.se, där du ser platserna, förarna och "
            "abonnemanget. Samma inloggning fungerar i appen.\n\n"
            "Länken fungerar en gång och inbjudan gäller i 14 dagar. Har länken gått ut: gå till "
            f"{portal_url()} och tryck \"Glömt lösenord\" med {invite.email}.\n\n"
            "Väntade du dig inte det här mejlet kan du strunta i det.\n"
            + _SIGNATURE
        ),
        payload={
            "inviteId": str(invite.id), "kind": "member_invite",
            "button": {"url": link, "label": "Logga in och välj lösenord"},
        },
        key_parts=(invite.id, send_no),
    )
