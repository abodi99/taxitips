"""
Riktiga tips i ett län, för mejl: säljmejlets exempel (fleet/outreach.py) och
provmejlen (fleet/nurture.py).

**Bara det appen faktiskt skickade.** "Pushat" betyder att `notified_at` är
satt (det skrivs bara av push-steget, invariant 1), och ett tips som personalen
tagit bort efter förarnas rapporter (`suppressed_at`) nämns aldrig. Ett mejl som
säger "appen tipsade om det här" ska gå att visa i loggen.

**Gallringen tar tipsen efter sju dygn** (core/repository.purge_old, på
`end_time`). Det som räknas här är därför högst den senaste veckan; äldre
siffror finns inte kvar att räkna.
"""

from __future__ import annotations

from datetime import datetime

from django.utils import timezone


def pushed(county_code: str, *, since: datetime | None = None, until: datetime | None = None):
    """Tips i länet som pushades (och inte tagits bort), nyast först."""
    from core.models import Opportunity

    rows = Opportunity.objects.filter(
        county_code=str(county_code or ""), notified_at__isnull=False, suppressed_at__isnull=True,
    )
    if since is not None:
        rows = rows.filter(notified_at__gte=since)
    if until is not None:
        rows = rows.filter(notified_at__lt=until)
    return rows.order_by("-notified_at")


def counts(county_code: str, *, since: datetime, until: datetime) -> tuple[int, int]:
    """(tips som dök upp, tips som pushades) i länet under perioden."""
    from core.models import Opportunity

    if not county_code:
        return 0, 0
    shown = Opportunity.objects.filter(
        county_code=str(county_code), suppressed_at__isnull=True,
        computed_at__gte=since, computed_at__lt=until,
    ).count()
    sent = pushed(county_code, since=since, until=until).count()
    return shown, sent


def examples(county_code: str, *, since: datetime, until: datetime, limit: int = 3) -> list[dict]:
    """
    Några pushade tips: titel och svensk tid. Samma titel en gång (ett tåg
    som ställs in i tre steg ger annars tre rader om samma sak).
    """
    if not county_code:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for row in pushed(county_code, since=since, until=until).values("title", "notified_at")[:limit * 4]:
        title = " ".join((row["title"] or "").split())
        if not title or title in seen:
            continue
        seen.add(title)
        out.append({"title": title, "at": timezone.localtime(row["notified_at"])})
        if len(out) >= limit:
            break
    return out


def county_for_trial(trial) -> str:
    """Länet provets plats har (baslänet), eller tomt om kunden inte valt ännu."""
    from fleet.models import License, LicenseCounty

    licenses = License.objects.filter(trial_id=trial.id).order_by("created_at")
    for code in licenses.values_list("base_county", flat=True):
        if code:
            return str(code)
    code = (
        LicenseCounty.objects.filter(license__trial_id=trial.id)
        .order_by("active_from").values_list("county_code", flat=True).first()
    )
    return str(code or "")


def county_name(code: str) -> str:
    from core.areas import COUNTIES

    return dict(COUNTIES).get(str(code), str(code))
