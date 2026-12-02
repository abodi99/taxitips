"""
HTTP-API:t för kundlivscykeln.

Två sorters ingång, med olika bevis:

* **Förarens** -- `X-Device-Token`. Parkoppling, bilval, skiftbyte. Ger aldrig
  administrativ behörighet, oavsett vad klienten påstår.
* **Administratörens** -- `Authorization: Bearer <supabase-jwt>`. Bilar,
  telefoner, län, beställningar, uppsägning. Varje anrop går genom
  `access.principal_for` och `roles.require` -- behörigheten kontrolleras på
  servern, inte i menyn.

Ingen vy här läser ett belopp från klienten. Priset räknas i fleet/pricing.py
och beställningen bär den uträkning kunden såg.

Svaren har samma form som resten av appens API (se core/api.py): `_json` med
CORS, svenska felmeddelanden och ett maskinläsbart `reason` bredvid.
"""

from __future__ import annotations

import json
import logging
import uuid

from django.db import transaction
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from billing.models import Company, CompanyMember
from core.api import _json
from core import areas
from core.tip_reports import TipReportError
from fleet import (
    account_deletion,
    accounts,
    access,
    bankid,
    archive,
    audit,
    commerce,
    company_details,
    continue_link,
    county_changes,
    device_swaps,
    discounts,
    driver_invites,
    features,
    grants,
    licensing,
    membership,
    ownership,
    notifications,
    orders,
    orgnr,
    pairing,
    ratelimit,
    risk,
    roles,
    sales,
    sessions,
    stripe_sync,
    support,
    trials,
)
from fleet.models import (
    ChangeReview,
    OwnershipTransfer,
    CompanyProfile,
    DeviceApproval,
    License,
    LicenseCounty,
    Order,
    PendingChange,
    Subscription,
    Trial,
    Vehicle,
    VehicleAssignment,
    VehicleSession,
)
from fleet.roles import Perm, PermissionDenied

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Felhantering
# ---------------------------------------------------------------------------

# Alla domänfel bär samma tre fält (reason, message, status), så vyerna slipper
# en except-gren per modul. Ett fel utan begripligt meddelande blir ett
# supportärende; det är billigare att kräva formen här.
_DOMAIN_ERRORS = (
    account_deletion.AccountDeletionError,
    accounts.AccountError,
    archive.ArchiveError,
    pairing.PairingError,
    driver_invites.DriverInviteError,
    device_swaps.DeviceSwapError,
    county_changes.CountyChangeError,
    sessions.SessionError,
    grants.GrantError,
    licensing.LicensingError,
    membership.MembershipError,
    orders.OrderError,
    trials.TrialError,
    risk.ReviewRequired,
    ratelimit.RateLimited,
    ownership.OwnershipError,
    sales.SalesError,
    support.SupportError,
    discounts.DiscountError,
    TipReportError,
    PermissionDenied,
    bankid.BankIdError,
    continue_link.ContinueLinkError,
)


def _error(request, exc):
    payload = {
        "ok": False,
        "reason": getattr(exc, "reason", "error"),
        "message": getattr(exc, "message", "Något gick fel."),
    }
    detail = getattr(exc, "detail", None)
    if detail:
        payload["detail"] = detail
    return _json(request, payload, status=getattr(exc, "status", 400))


def _body(request) -> dict:
    try:
        return json.loads(request.body or b"{}")
    except ValueError:
        return {}


def handle(view):
    """Fångar domänfelen. Oväntade fel loggas och blir 500 utan intern text."""

    def wrapper(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except _DOMAIN_ERRORS as exc:
            return _error(request, exc)
        except Exception:
            log.exception("fleet.api: oväntat fel i %s", view.__name__)
            return _json(
                request,
                {"ok": False, "reason": "internal_error", "message": "Något gick fel."},
                status=500,
            )

    wrapper.__name__ = view.__name__
    return wrapper


def _principal(request, permission: str | None = None) -> roles.Principal:
    principal = access.principal_for(request)
    if principal.user_id is None:
        raise PermissionDenied("login_required", "Logga in för att fortsätta.", status=401)
    if permission:
        roles.require(principal, permission)
    return principal


def _company_license(principal: roles.Principal, license_id) -> License:
    license = License.objects.filter(id=license_id, company_id=principal.company_id).first()
    if license is None:
        raise licensing.LicensingError("unknown_license", "Licensen finns inte.", status=404)
    return license


def _company_vehicle(principal: roles.Principal, vehicle_id) -> Vehicle:
    vehicle = Vehicle.objects.filter(id=vehicle_id, company_id=principal.company_id).first()
    if vehicle is None:
        raise licensing.LicensingError("unknown_vehicle", "Bilen finns inte.", status=404)
    return vehicle


# ---------------------------------------------------------------------------
# Förarens vägar
# ---------------------------------------------------------------------------


@csrf_exempt
@require_POST
@handle
def pair(request):
    """
    POST /api/fleet/pair -- lös in engångskoden.

    Svaret bär hemligheten EN gång. Appen lägger den i plattformens säkra
    lagring; servern har bara hashen.
    """
    body = _body(request)
    result = pairing.redeem_code(
        code=body.get("code", ""),
        installation_id=body.get("installation_id", ""),
        label=body.get("label", ""),
        platform=body.get("platform", ""),
        push_token=(body.get("push_token") or "").strip() or None,
    )
    _start_trial_on_first_phone(result.company_id)
    return _json(request, {"ok": True, **result.as_dict()})


def _start_trial_on_first_phone(company_id) -> None:
    """Startar ett väntande prov vid första aktiveringen.

    Självregistreringen startar numera provet direkt vid e-postbekräftelsen
    (fleet/registration.py), så den vägen har redan en aktiv period här. Kvar
    är prov som en säljare lagt upp (fleet/sales.py) -- de startar fortfarande
    vid första telefonen/sessionen.
    """
    trial = trials.active_trial(company_id)
    if trial is not None and trial.status == Trial.Status.PENDING:
        trials.start_trial(trial)
        company = Company.objects.filter(id=company_id).first()
        notifications.trial_started(company_id, (company.email if company else ""), trial)


@csrf_exempt
@require_POST
@handle
def claim_driver_invite(request):
    """
    POST /api/fleet/driver-invites/claim -- förarens inloggning blir ett
    godkännande för bilen hen bjöds in till.

    Bär förarens Supabase-inloggning (`Authorization: Bearer`) och telefonens
    installations-id. E-postadressen och kontot läses ur den VERIFIERADE
    token, aldrig ur anropet. Svaret har samma form som `pair`: hemligheten
    lämnar servern EN gång.
    """
    from core.entitlement import verify_supabase_jwt

    auth = request.headers.get("Authorization", "")
    payload = verify_supabase_jwt(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    if not payload:
        raise PermissionDenied("login_required", "Logga in för att fortsätta.", status=401)
    body = _body(request)
    result = driver_invites.claim_invite(
        user_id=str(payload.get("sub") or ""),
        email=str(payload.get("email") or ""),
        installation_id=body.get("installation_id", ""),
        label=body.get("label", ""),
        platform=body.get("platform", ""),
        push_token=(body.get("push_token") or "").strip() or None,
    )
    _start_trial_on_first_phone(result.company_id)
    return _json(request, {"ok": True, **result.as_dict()})


@csrf_exempt
@require_POST
@handle
def driver_login_start(request):
    """
    POST /api/fleet/driver-login/start {"email": "..."}

    Föraren skriver sin e-post. Finns en inbjudan mejlas en kod
    (fleet/driver_login.py). Svaret är detsamma oavsett, så att ingen kan
    pröva fram vilka adresser som är inbjudna.
    """
    from fleet import bolagsverket, driver_login

    driver_login.start(_body(request).get("email", ""), client_ip=bolagsverket.client_ip(request) or "")
    return _json(request, {
        "ok": True,
        "message": "Om din chef har bjudit in dig kommer en kod till din e-post strax.",
    })


@csrf_exempt
@require_POST
@handle
def driver_login_verify(request):
    """
    POST /api/fleet/driver-login/verify {email, code, installation_id, platform?, push_token?}

    Rätt kod kopplar telefonen till bilen i förarens inbjudan. Svaret har samma
    form som `pair` och `driver-invites/claim`: hemligheten lämnar servern EN gång.
    """
    from fleet import bolagsverket, driver_login

    body = _body(request)
    result = driver_login.verify(
        body.get("email", ""), body.get("code", ""),
        installation_id=body.get("installation_id", ""),
        label=body.get("label", ""), platform=body.get("platform", ""),
        push_token=(body.get("push_token") or "").strip() or None,
        client_ip=bolagsverket.client_ip(request) or "",
    )
    _start_trial_on_first_phone(result.company_id)
    return _json(request, {"ok": True, **result.as_dict()})


@require_GET
@handle
def registry_lookup(request):
    """
    GET /api/fleet/registry?orgNumber=556677-8899

    Registreringen i appen: användaren skriver organisationsnumret och ser
    direkt bolagets namn och postadress från Bolagsverket, i stället för att
    skriva av dem. Enskild firma finns inte i registret -- då skriver kunden
    bara firmanamnet. Körs innan kontot finns, därför utan inloggning -- men
    med broms per IP-adress och ett tak för alla. Inget om huruvida bolaget
    redan är kund hos TaxiTips.
    """
    from fleet import bolagsverket

    raw = request.GET.get("orgNumber", "")
    if not orgnr.is_valid(raw, "SE"):
        return _json(request, {"ok": True, "valid": False, "available": True, "registry": None})
    if not bolagsverket.configured():
        return _json(request, {"ok": True, "valid": True, "available": False, "registry": None})
    ratelimit.enforce(ratelimit.REGISTRY_LOOKUP, bolagsverket.client_ip(request) or "unknown")
    ratelimit.enforce(ratelimit.REGISTRY_LOOKUP_ALL, "all")
    info = bolagsverket.try_lookup(orgnr.normalize(raw, "SE"))
    return _json(request, {
        "ok": True, "valid": True, "available": info is not None,
        "registry": bolagsverket.public_view(info) if info is not None else None,
    })


@require_GET
@handle
def driver_status(request):
    """
    GET /api/fleet/me -- vad den här telefonen får, och vilken bil den kör.

    Appen anropar den vid start: svaret säger om telefonen är godkänd, vilka
    bilar den kan välja, om någon annan har bilen, och till när åtkomsten
    gäller.
    """
    now = timezone.now()
    token = request.headers.get("X-Device-Token") or request.GET.get("device_token")
    device, credential, how = access.device_for_token(token)
    if device is None:
        return _json(request, {"ok": False, "reason": how}, status=401)

    resolved = access.resolve(request, now)
    approvals = list(
        DeviceApproval.objects.filter(
            device_id=device.id, status=DeviceApproval.Status.ACTIVE
        ).select_related("vehicle", "license")
    )
    session = sessions.active_session_for_device(device.id)

    vehicles = []
    for approval in approvals:
        holder = sessions.active_session_for_license(approval.license_id)
        vehicles.append({
            "licenseId": str(approval.license_id),
            "vehicleId": str(approval.vehicle_id),
            "plate": approval.vehicle.plate,
            "label": approval.label or approval.vehicle.label,
            "baseCounty": approval.license.base_county,
            "counties": list(access.license_counties(approval.license_id, now)),
            "occupied": bool(holder and str(holder.device_id) != str(device.id)),
            "occupiedBy": (
                sessions.holder_label(holder)
                if holder and str(holder.device_id) != str(device.id) else ""
            ),
            "isMine": bool(session and str(session.license_id) == str(approval.license_id)),
        })

    company = Company.objects.filter(id=device.company_id).first()
    # `device`/`company` behålls för appens äldre getDeviceMe-form (Inställningar
    # och push-fallback). Parkopplade telefoner har ingen rad i devices.token som
    # den gamla RPC:n device_by_token kan hitta — utan dem blev Inställningar
    # PostgrestException.
    return _json(request, {
        "ok": True,
        "deviceId": str(device.id),
        "companyId": str(device.company_id),
        "device": {
            "id": str(device.id),
            "label": device.label or "",
            "company_id": str(device.company_id),
        },
        "company": {
            "id": str(device.company_id),
            "name": company.name if company else "",
        },
        "credentialScheme": (credential.scheme if credential else "legacy_plaintext"),
        "vehicles": vehicles,
        "session": (
            {
                "sessionId": str(session.id),
                "licenseId": str(session.license_id),
                "vehicleId": str(session.vehicle_id),
                "startedAt": session.started_at.isoformat(),
            }
            if session else None
        ),
        **resolved.as_dict(),
    })


@csrf_exempt
@require_POST
@handle
def session_start(request):
    """
    POST /api/fleet/session -- ta bilen, eller ta över den.

    Utan `force` svarar den `takeover_required` med uppgift om vem som har
    bilen. Appen frågar föraren; `force: true` är svaret på den frågan.
    """
    body = _body(request)
    token = request.headers.get("X-Device-Token") or body.get("device_token")
    device, _credential, how = access.device_for_token(token)
    if device is None:
        return _json(request, {"ok": False, "reason": how}, status=401)

    license_id = body.get("license_id")
    if not license_id:
        raise sessions.SessionError("license_required", "Välj vilken bil du kör.", status=400)
    license = License.objects.filter(id=license_id, company_id=device.company_id).first()
    if license is None:
        raise sessions.SessionError("unknown_license", "Licensen finns inte.", status=404)

    window = access.company_window(device.company_id)
    if not window.ok:
        return _json(
            request,
            {"ok": False, "reason": window.reason, "message": access._window_message(window.reason)},
            status=403,
        )

    force = bool(body.get("force"))
    if force:
        # Riskkontrollen gäller övertagandet, inte åtkomsten: den som kör nu
        # påverkas inte medan ärendet granskas (§4).
        risk.guard_takeover(license)

    result = sessions.start_session(device_id=device.id, license_id=license.id, force=force)
    return _json(request, {"ok": True, **result.as_dict()})


@csrf_exempt
@require_POST
@handle
def session_end(request):
    """POST /api/fleet/session/end -- lämna bilen."""
    token = request.headers.get("X-Device-Token") or _body(request).get("device_token")
    device, _credential, how = access.device_for_token(token)
    if device is None:
        return _json(request, {"ok": False, "reason": how}, status=401)
    session = sessions.active_session_for_device(device.id)
    if session is None:
        return _json(request, {"ok": True, "reason": "no_active_session"})
    sessions.end_session(session, reason=VehicleSession.EndReason.DRIVER_END)
    return _json(request, {"ok": True})


@csrf_exempt
@require_POST
@handle
def join_request(request):
    """
    POST /api/fleet/join-request -- bolagskoden hittar företaget. Inget mer.

    Ingen token, ingen åtkomst, ingen administratörsbehörighet. Koden lägger en
    ansökan som en administratör ser i portalen och besvarar med en
    engångskod (§2).
    """
    body = _body(request)
    code = (body.get("join_code") or "").strip().upper()
    installation_id = (body.get("installation_id") or "").strip()
    if not code or not installation_id:
        raise pairing.PairingError(
            "missing_fields", "Bolagskod och installations-id krävs."
        )
    company = Company.objects.filter(join_code=code).first()
    if company is None:
        # Samma svar oavsett: en okänd kod ska inte gå att skilja från en känd.
        return _json(request, {
            "ok": True,
            "message": "Ansökan skickad. Din administratör godkänner telefonen med en kod.",
        })
    pairing.create_join_request(
        company=company, installation_id=installation_id, label=body.get("label", "")
    )
    return _json(request, {
        "ok": True,
        "companyName": company.name,
        "message": "Ansökan skickad. Din administratör godkänner telefonen med en kod.",
    })


# ---------------------------------------------------------------------------
# Administratörens vägar: översikt
# ---------------------------------------------------------------------------


@require_GET
@handle
def company_overview(request):
    """
    GET /api/fleet/company -- Översikt.

    Aktuell aktiv telefon per bil, köpta län, prov-/betalperiod, nästa
    betalning, introduktionens slut, väntande ändringar och öppna
    granskningar (§10).
    """
    principal = _principal(request, Perm.VIEW_COMPANY)
    now = timezone.now()
    company_id = principal.company_id
    if not company_id:
        return _json(request, {"ok": False, "reason": "no_company"}, status=403)

    company = Company.objects.filter(id=company_id).first()
    profile = CompanyProfile.objects.filter(company_id=company_id).first()
    subscription = orders.get_or_create_subscription(company_id)
    trial = trials.active_trial(company_id)

    invites_by_license: dict[str, list] = {}
    for invite in driver_invites.pending_for_company(company_id, now):
        invites_by_license.setdefault(str(invite.license_id), []).append(
            driver_invites.view(invite, now)
        )

    open_licenses = list(
        License.objects.filter(company_id=company_id).exclude(status=License.Status.CANCELED)
    )
    # Länbyten kvar den här månaden (fleet/county_changes.py), för alla bilar
    # i två frågor.
    county_change_rows = county_changes.summaries_for([lic.id for lic in open_licenses], now=now)

    rows = []
    for license in open_licenses:
        serving = sessions.current_vehicle(license)
        session = sessions.active_session_for_license(license.id)
        assignment = VehicleAssignment.objects.filter(
            license=license, ended_at__isnull=True
        ).first()
        rows.append({
            "licenseId": str(license.id),
            "status": license.status,
            "vehicle": serving.plate if serving else "",
            "vehicleId": str(serving.id) if serving else None,
            "assignmentKind": assignment.kind if assignment else "",
            "plannedReturn": (
                assignment.planned_end.isoformat()
                if assignment and assignment.planned_end else None
            ),
            "baseCounty": license.base_county,
            "scheduledBaseCounty": license.scheduled_base_county,
            "counties": list(access.license_counties(license.id, now)),
            "extraCounties": [
                c.county_code
                for c in LicenseCounty.objects.filter(
                    license=license, kind=LicenseCounty.Kind.EXTRA
                ).exclude(active_to__lte=now)
            ],
            "endsAt": license.ends_at.isoformat() if license.ends_at else None,
            "countyChanges": county_change_rows[str(license.id)],
            "activePhone": (
                {
                    "deviceId": str(session.device_id),
                    "label": sessions.holder_label(session),
                    "since": session.started_at.isoformat(),
                }
                if session else None
            ),
            "approvedPhones": [
                {
                    "approvalId": str(a.id),
                    "deviceId": str(a.device_id),
                    "label": a.label,
                    "approvedAt": a.approved_at.isoformat(),
                }
                for a in DeviceApproval.objects.filter(
                    license=license, status=DeviceApproval.Status.ACTIVE
                )
            ],
            # Förare som bjudits in med e-post men inte loggat in i appen än.
            "pendingInvites": invites_by_license.get(str(license.id), []),
            # Kontobaserat medlemskap (2026-10): vem som håller platsen.
            "assigneeUserId": str(license.assignee_user_id) if license.assignee_user_id else None,
            "assigneeEmail": license.assignee_email,
            "assignedAt": license.assigned_at.isoformat() if license.assigned_at else None,
            "assigned": bool(license.assignee_user_id or license.assignee_email),
        })

    pending = [
        {
            "id": str(p.id), "kind": p.kind,
            "effectiveAt": p.effective_at.isoformat(), "payload": p.payload,
        }
        for p in PendingChange.objects.filter(
            company_id=company_id, status=PendingChange.Status.PENDING
        ).order_by("effective_at")
    ]

    continue_rows = trials.continue_vehicles(company_id)
    return _json(request, {
        "ok": True,
        "company": {
            "id": str(company_id),
            "name": company.name if company else "",
            "orgNumber": orgnr.format_se(profile.org_number) if profile else "",
            "country": profile.country if profile else "SE",
            "verificationStatus": profile.verification_status if profile else "unverified",
            "suspended": accounts.company_block(company_id) is not None,
            "legacyAccessUntil": (
                profile.legacy_access_until.isoformat()
                if profile and profile.legacy_access_until else None
            ),
            # Kontakt och fakturering, som kunden själv kan ändra i portalen.
            "details": company_details.view(profile),
        },
        # Samma svar som förarens telefon får, med skälet: appen och portalen
        # visar det i stället för att räkna ut det själva.
        "access": _access_summary(company_id, now),
        "role": principal.role,
        "permissions": sorted(principal.permissions),
        "twoFactor": {
            "enforced": roles.two_factor_enforced(now),
            "satisfied": principal.has_two_factor,
        },
        "subscription": {
            "status": subscription.status,
            "priceVersion": subscription.price_version_id,
            "currentPeriodStart": (
                subscription.current_period_start.isoformat()
                if subscription.current_period_start else None
            ),
            "currentPeriodEnd": (
                subscription.current_period_end.isoformat()
                if subscription.current_period_end else None
            ),
            "cancelAtPeriodEnd": subscription.cancel_at_period_end,
            "accessUntil": (
                subscription.access_until.isoformat() if subscription.access_until else None
            ),
            "graceUntil": (
                subscription.grace_until.isoformat() if subscription.grace_until else None
            ),
            "introEndsAt": (
                subscription.intro_ends_at.isoformat() if subscription.intro_ends_at else None
            ),
            "renewalStopped": bool(subscription.renewal_stopped_at),
        },
        "trial": _trial_payload(trial, company_id) if trial else None,
        # Vad som ingår just nu (provet visar färre kategorier). Appens välkomst
        # och låsta kategorier läser det härifrån (fleet/features.py).
        "features": features.for_company(company_id, now).as_dict(),
        "licenses": rows,
        # "Fortsätt med provet" -- dit mejlen före och efter provslut länkar.
        # Provbilar och kontoplatser från appen (fleet/trials.py).
        "continueVehicles": continue_rows,
        # Månadspriset för fortsättningen, från fleet/pricing.py (samma uträkning
        # som mejlen och offerten). Bara för den som får se priser -- appen
        # visar aldrig ett pris (§9c), och föraren har inte den rätten.
        "continueOffer": (
            _continue_offer_view(company_id, continue_rows)
            if Perm.VIEW_BILLING in principal.permissions else None
        ),
        "licenseCount": licensing.billable_license_count(company_id),
        "extraCountyCount": licensing.extra_county_count(company_id, now),
        "pendingChanges": pending,
        "reviews": risk.customer_status(company_id),
        # Förarinbjudan med e-post. Av när servern saknar Supabase-nyckeln --
        # då visar portalen och appen bara koden, i stället för en knapp som
        # inte fungerar.
        "driverInvites": {"enabled": driver_invites.enabled()},
        # Länslistan för att välja baslän -- bara län med kollektivtrafik-realtid.
        "countyCatalog": areas.county_catalog(),
    })


# ---------------------------------------------------------------------------
# Bilar och telefoner
# ---------------------------------------------------------------------------


def _continue_offer_view(company_id, rows) -> dict | None:
    if not rows:
        return None
    offer = trials.continue_offer(company_id)
    if not offer:
        return None
    return {
        "count": offer["count"],
        "currency": offer["currency"],
        "monthlyOre": offer["monthly_ore"],
        "monthlyTotalOre": offer["monthly_total_ore"],
    }


def _access_summary(company_id, now) -> dict:
    window = access.company_window(company_id, now)
    return {
        "ok": window.ok,
        "reason": window.reason,
        "message": "" if window.ok else access._window_message(window.reason),
        "validUntil": window.valid_until.isoformat() if window.valid_until else None,
    }


def _trial_days(trial) -> int:
    if trial.started_at and trial.ends_at:
        seconds = (trial.ends_at - trial.started_at).total_seconds()
        # Avrundat: ett prov som förlängts mitt på dygnet är fortfarande "30 dagar".
        return max(1, round(seconds / 86400))
    return trial.planned_days or trials.TRIAL_DAYS


def _trial_payload(trial, company_id) -> dict:
    commit = commerce.trial_commit_status(company_id)
    return {
        "status": trial.status,
        # Provets längd i dagar. Innan klockan startat: samma regel som när
        # provet startar (fleet/trials.py: `trial.planned_days or TRIAL_DAYS`).
        # Ett pågående prov räknas från start och slut, så att ett förlängt prov
        # (extend_trial flyttar bara ends_at) visar sin verkliga längd.
        "plannedDays": _trial_days(trial),
        "startedAt": trial.started_at.isoformat() if trial.started_at else None,
        "endsAt": trial.ends_at.isoformat() if trial.ends_at else None,
        "vehicleLimit": trial.vehicle_limit,
        "vehiclesUsed": trials.trial_vehicle_count(trial),
        "requiresPaymentMethod": trial.requires_payment_method,
        "committed": commit["committed"],
        "cardOnFile": commit["cardOnFile"],
        "paymentUrl": commit["paymentUrl"],
        "firstChargeAt": (
            trial.ends_at.isoformat()
            if trial.ends_at and commit["cardOnFile"] else None
        ),
    }


@csrf_exempt
@require_POST
@handle
def create_vehicle(request):
    """POST /api/fleet/vehicles"""
    principal = _principal(request, Perm.MANAGE_VEHICLES)
    body = _body(request)
    vehicle = licensing.create_vehicle(
        company_id=principal.company_id, plate=body.get("plate", ""),
        label=body.get("label", ""), actor_user_id=principal.user_id,
    )
    return _json(request, {
        "ok": True, "vehicleId": str(vehicle.id), "plate": vehicle.plate,
    })


@csrf_exempt
@require_POST
@handle
def issue_pairing_code(request):
    """
    POST /api/fleet/pairing-codes -- godkänn en telefon för en bil.

    Koden i klartext returneras EN gång, tillsammans med en QR-nyttolast.
    """
    principal = _principal(request, Perm.MANAGE_DEVICES)
    body = _body(request)
    license = _company_license(principal, body.get("license_id"))
    vehicle = _company_vehicle(principal, body.get("vehicle_id"))
    risk.guard_pairing(vehicle)
    issued = pairing.issue_code(
        license=license, vehicle=vehicle, created_by=principal.user_id,
        label=body.get("label", ""),
    )
    return _json(request, {"ok": True, **issued.as_dict()})


@csrf_exempt
@require_http_methods(["GET", "POST"])
@handle
def driver_invites_view(request):
    """
    GET  /api/fleet/driver-invites -- väntande inbjudningar.
    POST /api/fleet/driver-invites {email, licenseId, vehicleId?, label?}
         -- bjud in en förare med e-post till en bil.

    Utan `vehicleId` gäller inbjudan bilen som licensen betjänar just nu.
    """
    principal = _principal(request, Perm.MANAGE_DEVICES)
    if request.method == "GET":
        now = timezone.now()
        return _json(request, {
            "ok": True,
            "enabled": driver_invites.enabled(),
            "invites": [
                driver_invites.view(i, now)
                for i in driver_invites.pending_for_company(principal.company_id, now)
            ],
        })
    body = _body(request)
    license = _company_license(principal, body.get("licenseId") or body.get("license_id"))
    vehicle_id = body.get("vehicleId") or body.get("vehicle_id")
    if vehicle_id:
        vehicle = _company_vehicle(principal, vehicle_id)
    else:
        vehicle = sessions.current_vehicle(license)
        if vehicle is None:
            raise licensing.LicensingError("unknown_vehicle", "Bilen finns inte.", status=404)
    risk.guard_pairing(vehicle)
    invite = driver_invites.create_invite(
        license=license, vehicle=vehicle, email=body.get("email", ""),
        label=body.get("label", ""), created_by=principal.user_id,
    )
    return _json(request, {"ok": True, "invite": driver_invites.view(invite)})


# ---------------------------------------------------------------------------
# Kontobaserat medlemskap (2026-10): ägaren tilldelar, appen tar en session
# ---------------------------------------------------------------------------


@require_GET
@handle
def memberships_view(request):
    """
    GET /api/fleet/memberships

    Bearer (app): kontots egna medlemskap, plus vilket som är aktivt i appen.
    Enhetstoken/ägare: företagets alla medlemskap, för portalen.
    """
    from core.entitlement import verify_supabase_jwt

    auth = request.headers.get("Authorization", "")
    payload = verify_supabase_jwt(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    if payload and payload.get("sub"):
        user_id = payload["sub"]
        # Lös in väntande e-posttilldelningar: den här endpointen är det första
        # en inbjuden förare träffar efter inloggning, så kontot ska knytas här.
        access._maybe_claim_memberships(payload, timezone.now())
        session = sessions.active_membership_session_for_user(user_id)
        return _json(request, {
            "ok": True,
            "memberships": [membership.view(m) for m in membership.memberships_for_user(user_id)],
            "activeLicenseId": str(session.license_id) if session else None,
        })
    principal = _principal(request, None)
    if not principal.company_id:
        raise PermissionDenied("no_company", "Inget företag.", status=403)
    return _json(request, {
        "ok": True,
        "memberships": [
            membership.view(m) for m in membership.memberships_for_company(principal.company_id)
        ],
    })


@csrf_exempt
@require_POST
@handle
def membership_session_start(request):
    """
    POST /api/fleet/membership-session {licenseId?, deviceId?, force?}

    App-sessionen för ett konto: en öppen rad per konto (fleet/sessions.py).
    Portalen tar aldrig en rad här och begränsas därför inte.
    """
    from core.entitlement import verify_supabase_jwt

    auth = request.headers.get("Authorization", "")
    payload = verify_supabase_jwt(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    if not payload or not payload.get("sub"):
        raise sessions.SessionError("login_required", "Logga in i appen.", status=401)
    user_id = payload["sub"]
    body = _body(request)
    license_id = body.get("licenseId") or body.get("license_id")
    if not license_id:
        row = membership.active_membership_for_user(user_id)
        if row is None:
            raise sessions.SessionError("membership_required", "Ingen plats på kontot.", status=404)
        license_id = row.id
    license = License.objects.filter(id=license_id).first()
    if license is None:
        raise sessions.SessionError("unknown_license", "Platsen finns inte.", status=404)
    window = access.company_window(license.company_id)
    if not window.ok:
        return _json(
            request,
            {"ok": False, "reason": window.reason, "message": access._window_message(window.reason)},
            status=403,
        )
    device_id = body.get("deviceId") or body.get("device_id") or payload["sub"]
    result = sessions.start_membership_session(
        user_id=user_id, license_id=license.id, device_id=device_id, force=bool(body.get("force")),
    )
    # Att ta medlemskapet i appen ÄR aktiveringen: provets klocka startar här,
    # precis som vid första telefonen i bilmodellen (samma funktion).
    _start_trial_on_first_phone(license.company_id)
    # Kontots telefon kör nu den här platsen: dess körområde följer platsens
    # län (t.ex. när ett beviljande ersatte provet), inte förra platsens.
    from fleet import device_prefs

    device_prefs.sync_devices_for_license(license)
    return _json(request, {"ok": True, **result.as_dict()})


@csrf_exempt
@require_POST
@handle
def membership_session_end(request):
    """POST /api/fleet/membership-session/end -- lämna medlemskapet i appen."""
    from core.entitlement import verify_supabase_jwt

    auth = request.headers.get("Authorization", "")
    payload = verify_supabase_jwt(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    if not payload or not payload.get("sub"):
        raise sessions.SessionError("login_required", "Logga in i appen.", status=401)
    session = sessions.active_membership_session_for_user(payload["sub"])
    if session is not None:
        from fleet.models import MembershipSession

        sessions.end_membership_session(session, reason=MembershipSession.EndReason.LEAVING)
    return _json(request, {"ok": True})


@csrf_exempt
@require_POST
@handle
def membership_assign(request, license_id):
    """
    POST /api/fleet/memberships/<id>/assign  {"mode": "self"|"email", "email": "..."}

    Ägaren registrerar medlemskapet på sig själv, eller tilldelar det till
    någon annan. En e-post tilldelas när kontot loggar in (claim_for_email).
    """
    principal = _principal(request, Perm.MANAGE_DEVICES)
    license = _company_license(principal, license_id)
    body = _body(request)
    mode = str(body.get("mode") or "self").strip().lower()
    if mode == "email":
        email = membership.normalize_email(body.get("email") or body.get("assignee_email") or "")
        # Samma regler som förarinbjudan: en spärrad adress bjuds inte in, och
        # mejlen bromsas per företag (personen får ett mejl med lösenordslänk).
        accounts.assert_email_allowed(email)
        ratelimit.enforce(ratelimit.DRIVER_INVITE_SEND, str(principal.company_id))
        updated = membership.assign_to_email(
            license=license, email=email, actor_user_id=principal.user_id,
        )
    else:
        updated = membership.assign_to_self(
            license=license, user_id=principal.user_id, actor_user_id=principal.user_id,
        )
    return _json(request, {"ok": True, "membership": membership.view(updated)})


@csrf_exempt
@require_POST
@handle
def membership_resend_invite(request, license_id):
    """
    POST /api/fleet/memberships/<id>/resend-invite -- "Skicka igen".

    Nytt mejl med en ny lösenordslänk till e-posten som platsen väntar på.
    Återkalla = ta bort tilldelningen (`unassign`) eller tilldela någon annan:
    då löser den gamla adressen inte längre in något.
    """
    principal = _principal(request, Perm.MANAGE_DEVICES)
    license = _company_license(principal, license_id)
    if license.assignee_email:
        accounts.assert_email_allowed(license.assignee_email)
    ratelimit.enforce(ratelimit.DRIVER_INVITE_RESEND, f"membership:{license.id}")
    ratelimit.enforce(ratelimit.DRIVER_INVITE_SEND, str(principal.company_id))
    membership.resend_invite(license, actor_user_id=principal.user_id)
    return _json(request, {"ok": True, "membership": membership.view(license)})


@csrf_exempt
@require_POST
@handle
def membership_unassign(request, license_id):
    """POST /api/fleet/memberships/<id>/unassign -- platsen blir otilldelad."""
    principal = _principal(request, Perm.MANAGE_DEVICES)
    license = _company_license(principal, license_id)
    updated = membership.unassign(license=license, actor_user_id=principal.user_id)
    return _json(request, {"ok": True, "membership": membership.view(updated)})


@csrf_exempt
@require_POST
@handle
def membership_county(request, license_id):
    """
    POST /api/fleet/memberships/<id>/county  {"base": "12", "extras": ["13"]}

    Platsen byter län direkt, provplats som betald (sedan 2026-11-10), högst två
    gånger per kalendermånad. Antingen företagets administratör (Bearer +
    MANAGE_VEHICLES) eller kontot medlemskapet är tilldelat -- det senare är
    flödet \"registrera dig, bekräfta med kod, tillbaka i appen och välj län\".
    """
    from core.entitlement import verify_supabase_jwt

    license = License.objects.filter(id=license_id).first()
    if license is None:
        raise membership.MembershipError("unknown_license", "Platsen finns inte.", status=404)
    body = _body(request)
    auth = request.headers.get("Authorization", "")
    payload = verify_supabase_jwt(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    user_id = (payload or {}).get("sub")
    if license.is_assigned_to(user_id):
        actor = user_id
    else:
        principal = _principal(request, Perm.MANAGE_VEHICLES)
        if str(principal.company_id) != str(license.company_id):
            raise PermissionDenied("not_allowed", "Du får inte ändra den här platsen.", status=403)
        actor = principal.user_id
    base, extras = membership.set_county(
        license=license, base=body.get("base") or "",
        extras=body.get("extras") or [], actor_user_id=actor,
    )
    return _json(request, {"ok": True, "base": base, "extras": extras, "membership": membership.view(license)})


@csrf_exempt
@require_POST
@handle
def membership_trial(request):
    """
    POST /api/fleet/memberships/trial  {"baseCounty": "12"}

    Appens steg efter att e-posten bekräftats: ägaren tar sin provplats och
    väljer län. Skapar platsen (utan bil, tilldelad kontot) första gången och
    sätter länen. Idempotent -- en andra gång byter den bara län. Flödet
    "registrera dig, bekräfta med kod, tillbaka i appen och välj län".
    """
    from core.entitlement import verify_supabase_jwt

    auth = request.headers.get("Authorization", "")
    payload = verify_supabase_jwt(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    if not payload or not payload.get("sub"):
        raise membership.MembershipError("login_required", "Logga in i appen.", status=401)
    body = _body(request)
    license = membership.ensure_trial_membership(
        user_id=payload["sub"], base_county=body.get("baseCounty") or body.get("base") or "",
    )
    return _json(request, {"ok": True, "membership": membership.view(license)})


BULK_INVITE_MAX_ROWS = 200


def _bulk_license(principal: roles.Principal, row: dict, open_licenses: list[License]) -> License:
    """
    Bilen för en rad i massinbjudan: `licenseId`, annars registreringsnumret,
    annars bolagets enda bil. Ett bolag med en bil ska inte behöva skriva
    regnumret på varje rad; ett med flera måste, annars gissar vi bil.
    """
    license_id = str(row.get("licenseId") or "").strip()
    if license_id:
        try:
            uuid.UUID(license_id)
        except ValueError as exc:
            raise licensing.LicensingError("unknown_license", "Licensen finns inte.", status=404) from exc
        return _company_license(principal, license_id)
    plate = licensing.normalize_plate(row.get("plate"))
    if plate:
        assignment = (
            VehicleAssignment.objects.filter(
                license__company_id=principal.company_id, vehicle__plate=plate,
                ended_at__isnull=True, license__in=open_licenses,
            )
            .select_related("license")
            .first()
        )
        if assignment is None:
            raise licensing.LicensingError(
                "unknown_vehicle", f"Bilen {plate} finns inte i företaget.", status=404,
            )
        return assignment.license
    if len(open_licenses) == 1:
        return open_licenses[0]
    raise licensing.LicensingError(
        "plate_required", "Skriv bilens registreringsnummer. Företaget har flera bilar.",
    )


@csrf_exempt
@require_POST
@handle
def driver_invites_bulk(request):
    """
    POST /api/fleet/driver-invites/bulk
         {"rows": [{"email": "...", "plate": "ABC123" | "licenseId": "...", "label": "Anna"}]}

    Massinbjudan för stora bolag: högst 200 rader per anrop. Varje rad går
    genom samma `create_invite` som en enskild inbjudan -- samma prövning,
    samma mejl -- och får ett eget svar `{email, ok, reason?, message?}`. En
    trasig rad stoppar inte de andra; varje lyckad rad är sparad för sig.
    """
    principal = _principal(request, Perm.MANAGE_DEVICES)
    rows = _body(request).get("rows")
    if not isinstance(rows, list) or not rows:
        raise driver_invites.DriverInviteError("rows_required", "Lägg till minst en förare.")
    if len(rows) > BULK_INVITE_MAX_ROWS:
        raise driver_invites.DriverInviteError(
            "too_many_rows",
            f"Högst {BULK_INVITE_MAX_ROWS} förare åt gången. Dela upp listan.",
        )
    ratelimit.enforce(ratelimit.DRIVER_INVITE_BULK_CALLS, str(principal.company_id))

    open_licenses = list(
        License.objects.filter(
            company_id=principal.company_id,
            status__in=[License.Status.ACTIVE, License.Status.TRIAL, License.Status.PENDING_CANCEL],
        )
    )
    now = timezone.now()
    seen: set[str] = set()
    results = []
    for raw in rows:
        row = raw if isinstance(raw, dict) else {}
        email = str(row.get("email") or "").strip()
        result = {"email": email}
        try:
            normalized = driver_invites.normalize_email(email)
            if normalized in seen:
                # Två rader med samma adress hade gett två mejl, och den andra
                # hade ersatt den första inbjudan.
                raise driver_invites.DriverInviteError(
                    "duplicate_email", "Adressen finns redan på en rad ovanför.",
                )
            seen.add(normalized)
            license = _bulk_license(principal, row, open_licenses)
            vehicle = sessions.current_vehicle(license)
            if vehicle is None:
                raise licensing.LicensingError("unknown_vehicle", "Bilen finns inte.", status=404)
            risk.guard_pairing(vehicle)
            invite = driver_invites.create_invite(
                license=license, vehicle=vehicle, email=normalized,
                label=str(row.get("label") or ""), created_by=principal.user_id, now=now,
                send_limit=ratelimit.DRIVER_INVITE_BULK,
            )
            result.update({"ok": True, "inviteId": str(invite.id), "plate": vehicle.plate})
        except _DOMAIN_ERRORS as exc:
            result.update({
                "ok": False,
                "reason": getattr(exc, "reason", "error"),
                "message": getattr(exc, "message", "Något gick fel."),
            })
        except Exception:
            # Ett oväntat fel på en rad får inte ta med sig de rader som redan
            # skickats: varje inbjudan är sin egen transaktion.
            log.exception("fleet.api: massinbjudan, oväntat fel på en rad")
            result.update({"ok": False, "reason": "internal_error", "message": "Något gick fel."})
        results.append(result)

    sent = sum(1 for r in results if r["ok"])
    return _json(request, {
        "ok": True, "sent": sent, "failed": len(results) - sent, "results": results,
    })


def _company_invite(principal: roles.Principal, invite_id):
    from fleet.models import DriverInvite

    invite = DriverInvite.objects.filter(id=invite_id, company_id=principal.company_id).first()
    if invite is None:
        raise driver_invites.DriverInviteError("unknown_invite", "Inbjudan finns inte.", status=404)
    return invite


@csrf_exempt
@require_POST
@handle
def resend_driver_invite(request, invite_id):
    """POST /api/fleet/driver-invites/<id>/resend -- ny länk och sju nya dagar."""
    principal = _principal(request, Perm.MANAGE_DEVICES)
    invite = driver_invites.resend_invite(
        _company_invite(principal, invite_id), actor_user_id=principal.user_id
    )
    return _json(request, {"ok": True, "invite": driver_invites.view(invite)})


@csrf_exempt
@require_POST
@handle
def revoke_driver_invite(request, invite_id):
    """POST /api/fleet/driver-invites/<id>/revoke -- inbjudan kan inte längre lösas in."""
    principal = _principal(request, Perm.MANAGE_DEVICES)
    driver_invites.revoke_invite(
        _company_invite(principal, invite_id), actor_user_id=principal.user_id
    )
    return _json(request, {"ok": True})


@csrf_exempt
@require_POST
@handle
def block_approval(request, approval_id):
    """
    POST /api/fleet/approvals/<id>/block -- spärra en borttappad telefon.

    Kräver inte tillgång till telefonen, tar effekt omedelbart och avslutar
    den aktiva sessionen (§2).
    """
    principal = _principal(request, Perm.MANAGE_DEVICES)
    approval = DeviceApproval.objects.filter(
        id=approval_id, company_id=principal.company_id
    ).first()
    if approval is None:
        raise licensing.LicensingError("unknown_approval", "Telefonen finns inte.", status=404)
    pairing.block_device(
        approval=approval, actor_user_id=principal.user_id,
        reason=_body(request).get("reason", "lost_phone"),
    )
    notifications.device_blocked(principal.company_id, approval)
    return _json(request, {"ok": True})


@csrf_exempt
@require_POST
@handle
def change_license_vehicle(request, license_id):
    """
    POST /api/fleet/licenses/<id>/vehicle

    `mode`: permanent | temporary | return. Permanent byte bevarar
    betalperiod, län och provhistorik och återkallar den gamla bilens åtkomst.
    """
    principal = _principal(request, Perm.MANAGE_VEHICLES)
    body = _body(request)
    license = _company_license(principal, license_id)
    mode = (body.get("mode") or "permanent").strip()

    if mode == "return":
        assignment = licensing.return_from_replacement(
            license=license, actor_user_id=principal.user_id
        )
    else:
        vehicle = _company_vehicle(principal, body.get("vehicle_id"))
        if mode == "temporary":
            planned_end = body.get("planned_end")
            if planned_end:
                from django.utils.dateparse import parse_datetime

                planned_end = parse_datetime(planned_end)
            assignment = licensing.start_temporary_replacement(
                license=license, replacement_vehicle=vehicle,
                planned_end=planned_end, actor_user_id=principal.user_id,
            )
        else:
            assignment = licensing.change_vehicle_permanently(
                license=license, new_vehicle=vehicle, actor_user_id=principal.user_id
            )
    return _json(request, {
        "ok": True, "assignmentId": str(assignment.id), "kind": assignment.kind,
        "vehicle": assignment.vehicle.plate,
        "message": "Telefonerna för den gamla bilen behöver godkännas på nytt.",
    })


# ---------------------------------------------------------------------------
# Beställningar
# ---------------------------------------------------------------------------


def _plan_from_body(company_id, body: dict, now=None) -> orders.ChangePlan:
    specs = [
        orders.VehicleSpec(
            plate=v.get("plate", ""), base_county=v.get("baseCounty", ""),
            label=v.get("label", ""), extra_counties=list(v.get("extraCounties") or []),
            # Ett medlemskap utan registreringsnummer: vem som ska hålla platsen
            # (kontot som köper, eller en annan e-post) följer med ordern.
            assign_self=bool(v.get("assignSelf")),
            assignee_email=(v.get("assigneeEmail") or "").strip(),
            # "Fortsätt med provet": provplatsen (utan bil) som platsen tar över.
            continue_license_id=str(v.get("continueLicenseId") or "").strip(),
        )
        for v in (body.get("addVehicles") or [])
    ]
    # `baseCountyChanges` (betalt baslänsbyte vid förnyelsen) är kvar bara för
    # äldre portalversioner. Sedan 2026-11-10 är det direkta bytet
    # (`memberships/<id>/county`) huvudvägen för alla platser; ett direkt byte
    # ersätter ett schemalagt här (county_changes._change_paid) och båda delar
    # samma månadsgräns, så vägarna motsäger inte varandra.
    return orders.plan_change(
        company_id,
        add_vehicles=specs,
        add_counties=body.get("addCounties") or [],
        remove_counties=body.get("removeCounties") or [],
        cancel_license_ids=body.get("cancelLicenseIds") or [],
        base_county_changes=body.get("baseCountyChanges") or [],
        now=now,
    )


@csrf_exempt
@require_POST
@handle
def quote(request):
    """
    POST /api/fleet/quote -- vad kostar ändringen?

    Visar kostnad nu, nästa period, moms, totalsumma och datum innan
    beställningen godkänns (§6). Ändrar ingenting.
    """
    principal = _principal(request, Perm.VIEW_BILLING)
    plan = _plan_from_body(principal.company_id, _body(request))
    # Säg nej redan vid offerten, så att kunden inte godkänner ett pris för
    # ett byte som sedan vägras.
    county_changes.assert_plan_allowed(
        county_changes.plan_changes(principal.company_id, plan.request["baseCountyChanges"])
    )
    return _json(request, {"ok": True, **plan.as_dict()})


@csrf_exempt
@require_POST
@handle
def create_order(request):
    """
    POST /api/fleet/orders -- lägg beställningen.

    Rättigheter träder i kraft först när betalningen är bekräftad av servern.
    Ett svar med `status: pending_payment` betyder precis det: ingenting har
    ändrats än.
    """
    principal = _principal(request, Perm.PURCHASE)
    company_details.require_company_details(principal.company_id)
    body = _body(request)
    company_details.require_consumer_terms(
        principal.company_id, body, actor_user_id=principal.user_id,
    )
    plan = _plan_from_body(principal.company_id, body)

    if not body.get("accepted"):
        raise orders.OrderError(
            "acceptance_required",
            "Kunden måste godkänna kvantitet, pris och betalningsdatum.",
        )

    payment = str(body.get("payment") or commerce.PAYMENT_CARD)
    if payment not in (commerce.PAYMENT_CARD, commerce.PAYMENT_INVOICE):
        payment = commerce.PAYMENT_CARD
    # Tillbaka till portalen efter Stripe-kassan (första abonnemanget med kort).
    from django.conf import settings

    portal = getattr(settings, "FLEET_PORTAL_URL", "https://taxitips.se/portal").rstrip("/")
    # Byggs här, inte ur anropet: kassan ska aldrig skicka kunden någon annanstans.
    success = f"{portal}?betalning=klar#medlemskap"
    cancel = f"{portal}?betalning=avbruten#medlemskap"

    def place():
        return commerce.place_order(
            principal.company_id, plan, created_by=principal.user_id, actor_kind="customer",
            payment=payment, idempotency=body.get("idempotency_key"),
            success_url=success, cancel_url=cancel,
        )

    if not plan.request["baseCountyChanges"]:
        order, payment_info = place()
    else:
        # Baslänsbyte räknas mot bilens två byten i månaden när kunden
        # beställer det (fleet/county_changes.py). Kontroll, beställning och
        # bokföring i samma transaktion med licenserna låsta: två flikar som
        # beställer samtidigt ska inte båda se "ett kvar". Samma beställning
        # igen är inget nytt byte -- varken en dubbelklick (samma nyckel) eller
        # ett nytt försök på en avbruten betalning, där `create_order`
        # återanvänder den obetalda ordern (fleet/orders.py). Utan det sista
        # hade ett återförsök kunnat få `county_change_limit` för ett byte som
        # redan räknats på just den ordern.
        key = body.get("idempotency_key") or orders.idempotency_key(principal.company_id, plan)
        with transaction.atomic():
            changes = county_changes.plan_changes(
                principal.company_id, plan.request["baseCountyChanges"], lock=True,
            )
            already_placed = Order.objects.filter(idempotency_key=key).exists()
            if not already_placed and not body.get("idempotency_key"):
                already_placed = (
                    orders.find_reusable_order(principal.company_id, plan) is not None
                )
            if not already_placed:
                county_changes.assert_plan_allowed(changes)
            order, payment_info = place()
            county_changes.record_plan(changes, order=order, actor_user_id=principal.user_id)
    notifications.order_confirmed(order)
    return _json(request, {
        "ok": True,
        "orderId": str(order.id),
        "status": order.status,
        # Stripes betalsida. Rättigheterna ges när Stripe bekräftat betalningen,
        # inte när kunden kommer tillbaka från sidan.
        "paymentUrl": payment_info.get("paymentUrl"),
        "paymentError": payment_info.get("stripeError"),
        "totalNowOre": order.total_now_ore,
        "nextPeriodTotalOre": order.next_period_total_ore,
        "effectiveAt": order.effective_at.isoformat() if order.effective_at else None,
        "lines": order.lines,
        "termsVersion": order.terms_version,
    })


@csrf_exempt
@require_POST
@handle
def trial_commit(request):
    """
    POST /api/fleet/trial/commit -- fortsätt med provbilarna.

    Kunden betalar första perioden direkt i Stripe Checkout (inget Stripe-prov,
    fält för kampanjkod); provet övergår i medlemskapet när betalningen gått
    igenom (commerce.commit_trial_continuation). Inget säljs i appen -- den
    här vägen är bara för portalen.
    """
    from django.conf import settings

    principal = _principal(request, Perm.PURCHASE)
    company_details.require_company_details(principal.company_id)
    body = _body(request)
    company_details.require_consumer_terms(
        principal.company_id, body, actor_user_id=principal.user_id,
    )
    plan = _plan_from_body(principal.company_id, body)
    if not body.get("accepted"):
        raise orders.OrderError(
            "acceptance_required",
            "Godkänn vilka platser som fortsätter och att kortet sparas.",
        )
    portal = getattr(settings, "FLEET_PORTAL_URL", "https://taxitips.se/portal").rstrip("/")
    success = body.get("successUrl") or f"{portal}?trial_commit=ok#fortsatt"
    cancel = body.get("cancelUrl") or f"{portal}?trial_commit=cancel#fortsatt"
    order, info = commerce.commit_trial_continuation(
        principal.company_id, plan, created_by=principal.user_id,
        success_url=success, cancel_url=cancel,
        idempotency=body.get("idempotency_key"),
    )
    return _json(request, {
        "ok": True,
        "orderId": str(order.id),
        "status": order.status,
        "paymentUrl": info.get("paymentUrl"),
        "cardOnFile": info.get("cardOnFile", False),
        "alreadyCommitted": info.get("alreadyCommitted", False),
        "firstChargeAt": info.get("firstChargeAt"),
        "nextPeriodTotalOre": order.next_period_total_ore,
        "lines": order.lines,
    })


@csrf_exempt
@require_POST
@handle
def trial_commit_cancel(request):
    """POST /api/fleet/trial/commit/cancel -- ångra auto-förnyelse före första dragning."""
    principal = _principal(request, Perm.PURCHASE)
    result = commerce.cancel_trial_commit(
        principal.company_id, actor_user_id=principal.user_id,
    )
    return _json(request, result)


@csrf_exempt
@require_POST
@handle
def billing_portal(request):
    """
    POST /api/fleet/billing-portal -- Stripes portal för kort och fakturor.

    Antal bilar och uppsägning sköts i TaxiTips-portalen, inte här.
    """
    from django.conf import settings

    principal = _principal(request, Perm.VIEW_BILLING)
    body = _body(request)
    subscription = orders.get_or_create_subscription(principal.company_id)
    portal = getattr(settings, "FLEET_PORTAL_URL", "https://taxitips.se/portal").rstrip("/")
    return_url = body.get("returnUrl") or f"{portal}#abonnemang"
    try:
        url = stripe_sync.billing_portal_url(subscription, return_url)
    except stripe_sync.StripeUnavailable as exc:
        raise orders.OrderError("stripe_unavailable", str(exc), status=503) from exc
    except Exception as exc:
        raise orders.OrderError(
            "stripe_error", f"Stripe svarade med ett fel: {str(exc)[:300]}", status=502,
        ) from exc
    return _json(request, {"ok": True, "url": url})


@require_GET
@handle
def list_orders(request):
    """
    GET /api/fleet/orders -- beställningar och fakturareferenser.

    Åtkomlig även när liveinformationen är spärrad (§8): den här vyn kräver
    VIEW_BILLING, inte en giltig period.
    """
    principal = _principal(request, Perm.VIEW_BILLING)
    rows = [
        {
            "id": str(o.id), "kind": o.kind, "status": o.status,
            "createdAt": o.created_at.isoformat(),
            "totalNowOre": o.total_now_ore, "vatNowOre": o.vat_now_ore,
            "nextPeriodTotalOre": o.next_period_total_ore,
            "currency": o.currency, "lines": o.lines,
            "stripeInvoiceId": o.stripe_invoice_id,
            "paymentUrl": o.stripe_payment_url or None,
            "paidAt": o.paid_at.isoformat() if o.paid_at else None,
            "priceVersion": o.price_version_id,
            "termsVersion": o.terms_version,
        }
        for o in orders.visible_orders(principal.company_id, limit=100)
    ]
    return _json(request, {"ok": True, "orders": rows})


@csrf_exempt
@require_POST
@handle
def cancel(request):
    """POST /api/fleet/subscription/cancel"""
    principal = _principal(request, Perm.CANCEL_SUBSCRIPTION)
    change, _stripe = commerce.cancel_subscription(
        principal.company_id, actor_user_id=principal.user_id, actor_kind="customer",
        reason=_body(request).get("reason", ""),
    )
    notifications.cancellation_confirmed(principal.company_id, change.effective_at)
    return _json(request, {
        "ok": True,
        "effectiveAt": change.effective_at.isoformat(),
        "message": (
            "Abonnemanget avslutas vid periodens slut. Fram till dess fungerar "
            "allt som vanligt, och du kan ångra uppsägningen."
        ),
    })


@csrf_exempt
@require_POST
@handle
def undo_cancel(request):
    """POST /api/fleet/subscription/undo-cancel"""
    principal = _principal(request, Perm.CANCEL_SUBSCRIPTION)
    subscription, _stripe = commerce.undo_cancellation(
        principal.company_id, actor_user_id=principal.user_id, actor_kind="customer"
    )
    return _json(request, {
        "ok": True,
        "currentPeriodEnd": (
            subscription.current_period_end.isoformat()
            if subscription.current_period_end else None
        ),
    })


# ---------------------------------------------------------------------------
# Registrering, prov och säljarinbjudan
# ---------------------------------------------------------------------------


@csrf_exempt
@require_POST
@handle
def signup(request):
    """
    POST /api/fleet/signup -- knyter ett inloggat konto till ett företag och
    skapar provet i läget `pending`.

    Kräver inloggning (Supabase Auth har redan verifierat e-posten) och
    kontrollerade företagsuppgifter. Provet STARTAR inte här -- klockan börjar
    vid första telefonaktiveringen (§7).
    """
    principal = access.principal_for(request)
    if principal.user_id is None:
        raise PermissionDenied("login_required", "Logga in för att fortsätta.", status=401)

    body = _body(request)
    country = (body.get("country") or "SE").upper()
    org_number = body.get("orgNumber") or ""
    ratelimit.enforce(ratelimit.SIGNUP, f"{country}:{orgnr.normalize(org_number, country)}")

    if not orgnr.is_valid(org_number, country):
        raise trials.TrialError("invalid_org_number", "Organisationsnumret går inte att tolka.")
    # Samma kontroller som appens registrering (fleet/signup_checks.py), så att
    # den här äldre vägen inte blir en väg förbi dem.
    from fleet import registration

    checked = registration.precheck(
        org_number=org_number, contact_phone=str(body.get("contactPhone") or ""), country=country,
        # Bolaget är medlemmens eget; det ska inte nekas för att det redan finns.
        check_existing=False,
    )

    member = CompanyMember.objects.filter(user_id=principal.user_id, status="active").first()
    if member is None:
        raise PermissionDenied(
            "no_company", "Kontot hör inte till något företag ännu.", status=403
        )
    company_id = member.company_id

    profile, _created = CompanyProfile.objects.update_or_create(
        company_id=company_id,
        defaults={
            "country": country,
            "org_number": orgnr.normalize(org_number, country),
            "legal_name": body.get("legalName", ""),
            "contact_name": body.get("contactName", ""),
            "contact_role": body.get("contactRole", ""),
            "contact_email": body.get("contactEmail", ""),
            "contact_phone": checked.phone,
            "billing_email": body.get("billingEmail", ""),
            "billing_reference": body.get("billingReference", ""),
            # Ett organisationsnummer och en verifierad e-post är inte bevis på
            # företagsbehörighet (§7). Statusen börjar därför som obekräftad.
            "verification_status": CompanyProfile._meta.get_field(
                "verification_status"
            ).default,
        },
    )

    invite_code = (body.get("inviteCode") or "").strip()
    invite = None
    requires_payment_method = True
    if invite_code:
        invite = trials.find_invite(invite_code)
        if orgnr.normalize(invite.org_number, invite.country) != profile.org_number:
            raise trials.TrialError(
                "invite_org_mismatch", "Inbjudan gäller ett annat organisationsnummer."
            )
        requires_payment_method = False

    trial = trials.create_trial(
        company_id=company_id, country=country, org_number=org_number,
        source=(Trial.Source.SALES_INVITE if invite else Trial.Source.SELF_SIGNUP),
        invite=invite, requires_payment_method=requires_payment_method,
        actor_user_id=principal.user_id,
    )
    if invite is not None:
        trials.consume_invite(invite, company_id=company_id)

    orders.get_or_create_subscription(company_id)
    return _json(request, {
        "ok": True,
        "trialId": str(trial.id),
        "status": trial.status,
        "requiresPaymentMethod": requires_payment_method,
        "vehicleLimit": trial.vehicle_limit,
        "message": (
            "Provperioden startar när den första telefonen aktiveras."
            if requires_payment_method
            else "Kortfri provperiod. Utan beställning avslutas provet utan debitering."
        ),
    })


@csrf_exempt
@require_POST
@handle
def register(request):
    """
    POST /api/fleet/register -- appens registrering: nytt företag, kontot som
    ägare och en kortfri provperiod. Se fleet/registration.py.

        {"orgNumber": "556...", "companyName": "...", "contactName": "...",
         "contactPhone": "...", "vehicles": [{"plate": "ABC123", "baseCounty": "12"}]}

    E-postadressen läses ur den VERIFIERADE token, aldrig ur anropet.
    """
    from core.entitlement import verify_supabase_jwt
    from fleet import registration

    auth = request.headers.get("Authorization", "")
    payload = verify_supabase_jwt(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    if not payload:
        raise PermissionDenied("login_required", "Logga in för att fortsätta.", status=401)
    accounts.seen(payload)
    body = _body(request)
    country = (body.get("country") or "SE").upper()
    org_number = str(body.get("orgNumber") or "")
    ratelimit.enforce(ratelimit.SIGNUP, f"{country}:{orgnr.normalize(org_number, country)}")
    try:
        result = _register(registration, payload, body, org_number, country)
    except sales.SalesError as exc:
        if exc.reason == "company_exists":
            registration.report_duplicate_attempt(
                org_number, email=str(payload.get("email") or ""),
                user_id=payload.get("sub"), country=country,
            )
        raise
    trial = result.trial
    return _json(request, {
        "ok": True,
        "created": result.created,
        "companyId": str(result.company.id),
        "companyName": result.company.name,
        "trial": (
            {"status": trial.status, "vehicleLimit": trial.vehicle_limit,
             "vehiclesUsed": trials.trial_vehicle_count(trial),
             "endsAt": trial.ends_at.isoformat() if trial.ends_at else None}
            if trial else None
        ),
        "message": result.trial_message,
    }, status=201 if result.created else 200)


def _register(registration, payload, body, org_number, country):
    return registration.register(
        user_id=payload.get("sub"), email=str(payload.get("email") or ""),
        org_number=org_number, company_name=str(body.get("companyName") or ""),
        contact_name=str(body.get("contactName") or ""),
        contact_phone=str(body.get("contactPhone") or ""),
        vehicles=body.get("vehicles") or [], country=country, token_payload=payload,
        **_signup_fields(body),
    )


def _signup_fields(body: dict) -> dict:
    """Valfria fält i registreringen: var kunden hörde om oss och en värvningskod."""
    return {
        "signup_channel": str(body.get("signupChannel") or ""),
        "signup_detail": str(body.get("signupDetail") or ""),
        "referral_code": str(body.get("referralCode") or ""),
    }


# ---------------------------------------------------------------------------
# BankID: registrering och återställning (fleet/bankid.py)
# ---------------------------------------------------------------------------


def _bankid_ip(request) -> str:
    from fleet import bolagsverket

    return bolagsverket.client_ip(request) or "unknown"


@csrf_exempt
@require_POST
@handle
def bankid_start(request):
    """
    POST /api/fleet/bankid/start {"purpose": "register" | "recover"}
    -> {"orderRef", "autoStartToken", "qrStartToken", "qrStartSecret"}

    Utan inloggning. Bromsas per IP, som registeruppslaget.
    """
    ip = _bankid_ip(request)
    ratelimit.enforce(ratelimit.BANKID_START, ip)
    body = _body(request)
    return _json(request, {"ok": True, **bankid.start(purpose=str(body.get("purpose") or ""), end_user_ip=ip)})


@csrf_exempt
@require_POST
@handle
def bankid_collect(request):
    """
    POST /api/fleet/bankid/collect {"orderRef"}
    -> {"status": "pending", "message", "qrData"} | {"status": "failed", "message"}
     | {"status": "complete", "name", "givenName", "ticket"}

    Personnumret lämnar aldrig servern; biljetten bär bara dess nyckel.
    """
    ratelimit.enforce(ratelimit.BANKID_COLLECT, _bankid_ip(request))
    body = _body(request)
    return _json(request, {"ok": True, **bankid.collect(str(body.get("orderRef") or ""))})


@csrf_exempt
@require_POST
@handle
def bankid_cancel(request):
    """POST /api/fleet/bankid/cancel {"orderRef"}. Tyst om ordern inte finns."""
    body = _body(request)
    bankid.cancel(str(body.get("orderRef") or ""))
    return _json(request, {"ok": True})


@csrf_exempt
@require_POST
@handle
def bankid_register(request):
    """
    POST /api/fleet/bankid/register
        {"ticket", "email", "password", "contactPhone", "companyName",
         "accountKind": "private" | "company",
         "signupChannel"?, "signupDetail"?, "referralCode"?}

    `signupChannel` är meta | mejl | kollega | appbutik | annat (annat
    ignoreras), `referralCode` en kollegas kod (fleet/referrals.py).

    `accountKind` "private" = kör själv utan företag: inget företagsnamn behövs.
    Skapar kontot (bekräftat, ingen länk i mejlet), företaget och provet.
    Appen loggar sedan in med e-post och lösenord som vanligt.
    """
    from fleet import registration

    ratelimit.enforce(ratelimit.BANKID_REGISTER, _bankid_ip(request))
    body = _body(request)
    result = registration.register_with_bankid(
        ticket=str(body.get("ticket") or ""),
        email=str(body.get("email") or ""),
        password=str(body.get("password") or ""),
        contact_phone=str(body.get("contactPhone") or ""),
        company_name=str(body.get("companyName") or ""),
        account_kind=str(body.get("accountKind") or ""),
        **_signup_fields(body),
    )
    trial = result.trial
    return _json(request, {
        "ok": True,
        "created": True,
        "companyId": str(result.company.id),
        "companyName": result.company.name,
        "trial": (
            {"status": trial.status, "vehicleLimit": trial.vehicle_limit,
             "endsAt": trial.ends_at.isoformat() if trial.ends_at else None}
            if trial else None
        ),
        "message": result.trial_message,
    }, status=201)


@csrf_exempt
@require_POST
@handle
def bankid_login(request):
    """
    POST /api/fleet/bankid/login {"ticket"} -> {"email", "tokenHash"}

    Appen växlar `tokenHash` till en session hos Supabase Auth. Biljetten från
    BankID gäller en gång.
    """
    from fleet import registration

    ratelimit.enforce(ratelimit.BANKID_RECOVER, _bankid_ip(request))
    body = _body(request)
    result = registration.login_with_bankid(ticket=str(body.get("ticket") or ""))
    return _json(request, {"ok": True, **result})


@csrf_exempt
@require_POST
@handle
def bankid_recover(request):
    """
    POST /api/fleet/bankid/recover {"ticket", "newPassword"?, "newEmail"?}
    -> {"email"}: adressen att logga in med.
    """
    from fleet import registration

    ratelimit.enforce(ratelimit.BANKID_RECOVER, _bankid_ip(request))
    body = _body(request)
    result = registration.recover_with_bankid(
        ticket=str(body.get("ticket") or ""),
        new_password=str(body.get("newPassword") or ""),
        new_email=str(body.get("newEmail") or ""),
    )
    return _json(request, {"ok": True, **result})


@csrf_exempt
@require_POST
@handle
def register_check(request):
    """
    POST /api/fleet/register/check {"orgNumber", "contactPhone", "email"}

    Samma prövning som registreringen (registration.precheck), innan
    Supabase-kontot skapas. Utan inloggning, med samma broms per IP som
    registeruppslaget. Svarar med fältet som är fel. Att organisationsnumret
    redan har ett konto sägs (`company_exists`), men inte vems.
    """
    from fleet import bolagsverket, registration

    ratelimit.enforce(ratelimit.REGISTRY_LOOKUP, bolagsverket.client_ip(request) or "unknown")
    body = _body(request)
    try:
        checked = registration.precheck(
            org_number=str(body.get("orgNumber") or ""),
            contact_phone=str(body.get("contactPhone") or ""),
            email=str(body.get("email") or ""),
            country=str(body.get("country") or "SE"),
        )
    except sales.SalesError as exc:
        field = (
            "phone" if "phone" in exc.reason
            else "email" if "email" in exc.reason
            else "orgNumber"
        )
        return _json(request, {
            "ok": False, "reason": exc.reason, "field": field, "message": exc.message,
        }, status=exc.status)
    return _json(request, {
        "ok": True, "kind": checked.kind, "phone": checked.phone,
        "registryAvailable": checked.registry is not None,
    })


@csrf_exempt
@require_POST
@handle
def trial_vehicles(request):
    """
    POST /api/fleet/trial/vehicles {"vehicles": [{"plate": "ABC123", "baseCounty": "12"}]}

    Fler bilar i ett pågående prov, upp till provets gräns. Kostar ingenting:
    fler bilar EFTER provet är en beställning, och den läggs i kundportalen
    eller av en säljare -- aldrig i appen (fleet/registration.py).
    """
    principal = _principal(request, Perm.MANAGE_VEHICLES)
    trial = trials.active_trial(principal.company_id)
    if trial is None:
        raise trials.TrialError(
            "no_active_trial",
            "Företaget har ingen pågående provperiod. Fler platser beställs hos TaxiTips.",
        )
    with transaction.atomic():
        created = sales._add_trial_vehicles(
            trial, sales._vehicle_specs(_body(request).get("vehicles") or []),
            actor_user_id=principal.user_id, now=timezone.now(),
        )
    return _json(request, {
        "ok": True,
        "licenses": [str(license.id) for license in created],
        "vehiclesUsed": trials.trial_vehicle_count(trial),
        "vehicleLimit": trial.vehicle_limit,
    }, status=201)


@csrf_exempt
@require_POST
@handle
def claim_invite(request):
    """
    POST /api/fleet/claim-invite -- knyter det inloggade kontot till företaget
    som en säljare bjöd in dess e-postadress till (fleet/sales.py).

    E-postadressen läses ur den VERIFIERADE token, aldrig ur anropet: den som
    kan skicka ett påstående om en adress bevisar ingenting.
    """
    from core.entitlement import verify_supabase_jwt

    auth = request.headers.get("Authorization", "")
    payload = verify_supabase_jwt(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    if not payload:
        raise PermissionDenied("login_required", "Logga in för att fortsätta.", status=401)
    member = sales.claim_owner_invite(
        user_id=payload.get("sub"), email=str(payload.get("email") or "")
    )
    if member is None:
        return _json(request, {
            "ok": False, "reason": "no_invite",
            "message": "Det finns ingen inbjudan till den här e-postadressen.",
        }, status=404)
    return _json(request, {"ok": True, "companyId": str(member.company_id), "role": member.role})


@require_GET
@handle
def trial_eligibility(request):
    """GET /api/fleet/trial-eligibility?orgNumber=...&country=SE"""
    check = trials.eligibility(
        country=request.GET.get("country", "SE"),
        org_number=request.GET.get("orgNumber", ""),
    )
    return _json(request, {"ok": True, **check.as_dict()})


@csrf_exempt
@require_POST
@handle
def create_invite(request):
    """
    POST /api/fleet/invites -- säljarens kortfria inbjudan.

    Koden returneras en gång. `verificationNote` är obligatorisk: utan
    dokumenterad, verifierad företagskontakt skickas ingen inbjudan (§7).
    """
    principal = _principal(request, Perm.CREATE_SALES_INVITE)
    body = _body(request)
    invite, code = trials.create_invite(
        created_by=principal.user_id,
        country=body.get("country", "SE"),
        org_number=body.get("orgNumber", ""),
        company_name=body.get("companyName", ""),
        contact_name=body.get("contactName", ""),
        contact_email=body.get("contactEmail", ""),
        contact_phone=body.get("contactPhone", ""),
        verification_note=body.get("verificationNote", ""),
    )
    return _json(request, {
        "ok": True, "inviteId": str(invite.id), "code": code,
        "expiresAt": invite.expires_at.isoformat(),
    })


# ---------------------------------------------------------------------------
# Granskningar
# ---------------------------------------------------------------------------


@csrf_exempt
@require_POST
@handle
def resolve_review(request, review_id):
    """POST /api/fleet/reviews/<id>/resolve -- plattformens granskning."""
    principal = _principal(request, Perm.REVIEW_CASES)
    body = _body(request)
    review = ChangeReview.objects.filter(id=review_id).first()
    if review is None:
        raise licensing.LicensingError("unknown_review", "Ärendet finns inte.", status=404)
    risk.resolve_review(
        review, approved=bool(body.get("approved")), resolved_by=principal.user_id,
        note=body.get("note", ""),
    )
    return _json(request, {"ok": True, "status": review.status})


# ---------------------------------------------------------------------------
# Företag och behörigheter
# ---------------------------------------------------------------------------


@require_GET
@handle
def members_view(request):
    """
    GET /api/fleet/members -- vilka som kan logga in i företaget, och
    inbjudningar som inte använts. Alla i företaget får se listan; att ändra
    kräver MANAGE_MEMBERS.
    """
    from fleet import accounts
    from fleet.models import OwnerInvite

    principal = _principal(request, Perm.VIEW_COMPANY)
    rows = list(CompanyMember.objects.filter(company_id=principal.company_id, status="active"))
    emails = accounts.emails_for([m.user_id for m in rows])
    now = timezone.now()
    return _json(request, {
        "ok": True,
        "canManage": principal.can(Perm.MANAGE_MEMBERS),
        "roles": list(sales.CUSTOMER_INVITE_ROLES),
        "members": [
            {"userId": str(m.user_id), "email": emails.get(str(m.user_id), ""), "role": m.role,
             "isMe": str(m.user_id) == str(principal.user_id)}
            for m in rows
        ],
        "invites": [
            {"id": str(i.id), "email": i.email, "role": i.role,
             "expiresAt": i.expires_at.isoformat(), "expired": i.expires_at <= now}
            for i in OwnerInvite.objects.filter(
                company_id=principal.company_id, status=OwnerInvite.Status.PENDING
            ).order_by("-created_at")
        ],
    })


@csrf_exempt
@require_POST
@handle
def member_invite(request):
    """
    POST /api/fleet/members/invite {"email": "...", "role": "fleet_admin"|"finance"}

    Ägaren bjuder in en kollega. Mejlet har en inloggningslänk; kontot knyts
    till företaget när personen loggar in (claim_invite).
    """
    from fleet import accounts

    principal = _principal(request, Perm.MANAGE_MEMBERS)
    body = _body(request)
    role = str(body.get("role") or "fleet_admin")
    if role not in sales.CUSTOMER_INVITE_ROLES:
        raise sales.SalesError("invalid_role", "Välj en roll i listan.")
    company = Company.objects.get(id=principal.company_id)
    ratelimit.enforce(ratelimit.DRIVER_INVITE_SEND, f"member:{company.id}")
    inviter = accounts.email_for(principal.user_id) or ""
    invite = sales.invite_owner(
        company, str(body.get("email", "")), actor_user_id=principal.user_id,
        role=role, inviter=inviter, actor_kind="customer",
    )
    if not invite.mail_sent:
        # Utan mejl är inbjudan värdelös för kunden: hen kan inte ge länken vidare.
        sales.revoke_owner_invite(invite, actor_user_id=principal.user_id)
        raise sales.SalesError(
            "invite_unavailable",
            "Det gick inte att skicka inbjudan just nu. Försök igen om en stund.",
            status=503,
        )
    return _json(request, {"ok": True, "inviteId": str(invite.id), "email": invite.email})


@csrf_exempt
@require_POST
@handle
def member_invite_revoke(request, invite_id):
    """POST /api/fleet/members/invites/<id>/revoke"""
    from fleet.models import OwnerInvite

    principal = _principal(request, Perm.MANAGE_MEMBERS)
    invite = OwnerInvite.objects.filter(id=invite_id, company_id=principal.company_id).first()
    if invite is None:
        raise sales.SalesError("unknown_invite", "Inbjudan finns inte.", status=404)
    sales.revoke_owner_invite(invite, actor_user_id=principal.user_id)
    return _json(request, {"ok": True})


@csrf_exempt
@require_POST
@handle
def remove_member(request):
    """POST /api/fleet/members/remove -- vägrar lämna abonnemanget ägarlöst."""
    principal = _principal(request, Perm.MANAGE_MEMBERS)
    ownership.remove_member(
        company_id=principal.company_id,
        user_id=_body(request).get("user_id"),
        actor_user_id=principal.user_id,
    )
    return _json(request, {"ok": True})


@csrf_exempt
@require_POST
@handle
def transfer_ownership(request):
    """
    POST /api/fleet/ownership/transfer -- steg 1 av 2.

    Kräver ny autentisering (tvåfaktor när kravet är påslaget). Mottagaren
    måste acceptera innan något byter plats.
    """
    principal = _principal(request)
    transfer = ownership.request_transfer(
        company_id=principal.company_id, from_principal=principal,
        to_user_id=_body(request).get("to_user_id"),
    )
    return _json(request, {
        "ok": True, "transferId": str(transfer.id),
        "expiresAt": transfer.expires_at.isoformat(),
        "message": "Mottagaren måste acceptera innan ägarrollen byter plats.",
    })


@csrf_exempt
@require_POST
@handle
def accept_ownership(request, transfer_id):
    """POST /api/fleet/ownership/<id>/accept -- steg 2 av 2."""
    principal = _principal(request)
    transfer = OwnershipTransfer.objects.filter(
        id=transfer_id, company_id=principal.company_id
    ).first()
    if transfer is None:
        raise ownership.OwnershipError("unknown_transfer", "Överföringen finns inte.", 404)
    ownership.accept_transfer(transfer=transfer, by_user_id=principal.user_id)
    return _json(request, {"ok": True, "role": "company_owner"})


@csrf_exempt
@require_POST
@handle
def set_company_private(request):
    """
    POST /api/fleet/company/private -- kontot betalar som privatperson.

    Bara utan organisationsnummer och när ägaren legitimerat sig med BankID
    (company_details.mark_private).
    """
    principal = _principal(request, Perm.PURCHASE)
    return _json(request, {"ok": True, **company_details.set_private(principal)})


@csrf_exempt
@require_POST
@handle
def set_company_org_number(request):
    """
    POST /api/fleet/company/org-number {"orgNumber", "legalName"?}

    Första gången, för ett konto som registrerats med BankID. Namnet hämtas
    från Bolagsverket; `legalName` behövs bara när registret inte har bolaget.
    """
    principal = _principal(request, Perm.PURCHASE)
    ratelimit.enforce(ratelimit.REGISTRY_LOOKUP, str(principal.user_id))
    result = company_details.set_org_number(principal, _body(request))
    return _json(request, {"ok": True, **result})


@csrf_exempt
@require_POST
@handle
def update_company_details(request):
    """
    POST /api/fleet/company/details -- kontaktperson och faktureringsuppgifter.

        {"contactName", "contactPhone", "billingEmail", "billingReference",
         "billingAddress": {"line1", "line2", "postalCode", "city"}}

    Bara fälten som skickas ändras. Behörigheten prövas per område i
    fleet/company_details.py.
    """
    principal = _principal(request, Perm.VIEW_COMPANY)
    if not principal.company_id:
        raise PermissionDenied("no_company", "Kontot hör inte till något företag.", status=403)
    result = company_details.update(principal, _body(request))
    return _json(request, {"ok": True, **result})


@csrf_exempt
@require_POST
@handle
def close_account(request):
    """POST /api/fleet/company/close -- stoppar framtida förnyelse."""
    principal = _principal(request, Perm.CLOSE_ACCOUNT)
    result = ownership.close_account(
        company_id=principal.company_id, actor_user_id=principal.user_id
    )
    return _json(request, {"ok": True, **result})


@csrf_exempt
@require_POST
@handle
def delete_own_account(request):
    """
    POST /api/fleet/account/delete {"confirm": "radera"}

    Radera mitt konto, inifrån appen (Apple 5.1.1(v)). Inloggat konto
    (`Authorization: Bearer`) eller förarens telefon (`X-Device-Token`) --
    reglerna och vad som finns kvar efteråt står i fleet/account_deletion.py.
    """
    from core.entitlement import verify_supabase_jwt

    body = _body(request)
    auth = request.headers.get("Authorization", "")
    payload = verify_supabase_jwt(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    token = request.headers.get("X-Device-Token")
    device = None
    if token:
        device, _credential, _how = access.device_for_token(token)

    if payload and payload.get("sub"):
        result = account_deletion.delete_signed_in_account(
            user_id=str(payload["sub"]), email=str(payload.get("email") or ""),
            device=device, body=body,
        )
    elif device is not None:
        result = account_deletion.delete_driver_by_device(device=device, body=body)
    else:
        raise PermissionDenied("login_required", "Logga in för att fortsätta.", status=401)
    return _json(request, {"ok": True, **result})


@csrf_exempt
@require_POST
@handle
def trial_vehicle_county(request, license_id):
    """
    POST /api/fleet/trial/vehicles/<id>/county {"base": "01", "extras": ["12"]?}

    Ägaren byter län på en plats i appen eller portalen. Direkt och utan kostnad
    för både prov- och betalda platser (sedan 2026-11-10: priset är detsamma
    oavsett län). Högst två byten per plats och månad (`county_change_limit`,
    fleet/county_changes.py). Utan `extras` behålls platsens extra län.
    """
    principal = _principal(request, Perm.MANAGE_VEHICLES)
    license = _company_license(principal, license_id)
    body = _body(request)
    was_trial = license.status == License.Status.TRIAL
    result = county_changes.change_counties(
        license, base=body.get("base") or "",
        extras=list(body.get("extras") or []) if "extras" in body else None,
        actor_user_id=principal.user_id,
    )
    if was_trial:  # den betalda vägen loggar sig själv (seat_county_changed)
        audit.record(
            "trial_counties_set", company_id=principal.company_id, actor_user_id=principal.user_id,
            actor_kind="customer", subject_type="license", subject_id=license.id,
            detail={"base": result["base"], "extras": result["extras"], "counted": result["counted"]},
        )
    return _json(request, {"ok": True, **result})


@csrf_exempt
@require_POST
@handle
def trial_vehicle_remove(request, license_id):
    """POST /api/fleet/trial/vehicles/<id>/remove -- tar bort en provbil och frigör platsen."""
    principal = _principal(request, Perm.MANAGE_VEHICLES)
    license = _company_license(principal, license_id)
    ended = licensing.remove_trial_license(license)
    audit.record(
        "trial_vehicle_removed", company_id=principal.company_id, actor_user_id=principal.user_id,
        actor_kind="customer", subject_type="license", subject_id=license.id,
        detail={"sessions_ended": ended},
    )
    return _json(request, {"ok": True})


@csrf_exempt
@require_POST
@handle
def rename_approval(request, approval_id):
    """
    POST /api/fleet/approvals/<id>/label {"label": "Anna"}

    Namnet på en förares telefon, som det syns under bilen ("Kör: Anna").
    Skrivs både på godkännandet och på telefonen, så att samma namn syns
    oavsett vilken bil telefonen kör.
    """
    from billing.models import Device

    principal = _principal(request, Perm.MANAGE_DEVICES)
    approval = DeviceApproval.objects.filter(id=approval_id, company_id=principal.company_id).first()
    if approval is None:
        raise licensing.LicensingError("unknown_approval", "Telefonen finns inte.", status=404)
    label = " ".join(str(_body(request).get("label") or "").split())[:80]
    if not label:
        raise licensing.LicensingError("label_required", "Skriv ett namn.")
    DeviceApproval.objects.filter(id=approval.id).update(label=label)
    Device.objects.filter(id=approval.device_id, company_id=principal.company_id).update(label=label)
    audit.record(
        "device_renamed", company_id=principal.company_id, actor_user_id=principal.user_id,
        actor_kind="customer", subject_type="device", subject_id=approval.device_id,
        detail={"label": label},
    )
    return _json(request, {"ok": True, "label": label})


@csrf_exempt
@require_POST
@handle
def change_contracting_party(request):
    """POST /api/fleet/company/contracting-party -- öppnar ett granskningsärende."""
    principal = _principal(request, Perm.TRANSFER_OWNERSHIP)
    body = _body(request)
    review = ownership.change_contracting_party(
        company_id=principal.company_id, country=body.get("country", "SE"),
        org_number=body.get("orgNumber", ""), actor_user_id=principal.user_id,
        note=body.get("note", ""),
    )
    return _json(request, {
        "ok": True, "reviewId": str(review.id), "status": review.status,
        "message": review.customer_message,
    })


# ---------------------------------------------------------------------------
# "Fortsätt här": betalning i två tryck från mejlet (fleet/continue_link.py)
# ---------------------------------------------------------------------------
#
# Utan inloggning. Biljetten ligger i kroppen (aldrig i adressen, så att den
# inte hamnar i åtkomstloggarna) och ger bara rätt att läsa erbjudandet, ange
# organisationsnumret en gång och starta kassan för provets platser. Inget
# av de tre svaren eller anropen loggar biljetten.


def _continue_company(request, limit) -> tuple[str, dict]:
    ratelimit.enforce(limit, _bankid_ip(request))
    body = _body(request)
    return continue_link.read(body.get("token")), body


@csrf_exempt
@require_POST
@handle
def continue_offer(request):
    """POST /api/fleet/continue/offer {token} -> vad som fortsätter och vad det kostar."""
    company_id, _body_ = _continue_company(request, ratelimit.CONTINUE_OFFER)
    return _json(request, continue_link.offer(company_id))


@csrf_exempt
@require_POST
@handle
def continue_org_number(request):
    """POST /api/fleet/continue/org-number {token, orgNumber, legalName?} -- en gång, när numret saknas."""
    company_id, body = _continue_company(request, ratelimit.CONTINUE_ORG)
    ratelimit.enforce(ratelimit.REGISTRY_LOOKUP, _bankid_ip(request))
    result = continue_link.set_org_number(company_id, body)
    return _json(request, {"ok": True, **result})


@csrf_exempt
@require_POST
@handle
def continue_private(request):
    """POST /api/fleet/continue/private {token} -- betala som privatperson (BankID-konto)."""
    company_id, _body_ = _continue_company(request, ratelimit.CONTINUE_ORG)
    return _json(request, {"ok": True, **continue_link.choose_private(company_id)})


@csrf_exempt
@require_POST
@handle
def continue_checkout(request):
    """POST /api/fleet/continue/checkout {token, accepted: true} -> {paymentUrl, ...}"""
    company_id, body = _continue_company(request, ratelimit.CONTINUE_CHECKOUT)
    return _json(request, continue_link.checkout(company_id, body))


# ---------------------------------------------------------------------------
# Värvning (fleet/referrals.py)
# ---------------------------------------------------------------------------


@require_GET
@handle
def referral(request):
    """
    GET /api/fleet/referral -> {"code", "link", "rewarded"}

    Bolagets värvningskod, länken att dela och hur många kollegor som gett en
    gratis månad. Samma behörighet som översikten.
    """
    from fleet import referrals

    principal = _principal(request, Perm.VIEW_COMPANY)
    if not principal.company_id:
        return _json(request, {"ok": False, "reason": "no_company"}, status=403)
    return _json(request, {"ok": True, **referrals.summary(principal.company_id)})
