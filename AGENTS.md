# TaxiTips — handoff för en kodagent

Läs den här filen först. Den är verktygsneutral (Cursor, Antigravity, Claude
Code, vad som helst) och beskriver var systemet står, hur det körs, och
vilka regler som inte får brytas. `CLAUDE.md` innehåller uppdragsgivarens
ursprungliga briefing och prioritetsordning; den här filen är dagsläget.

Språk: koden och dokumentationen är på svenska. Behåll det. Fältnamn från
externa API:er skrivs som de heter i API:et (`AdvertisedTimeAtLocation`,
inte "annonserad tid").

---

## 1. Vad produkten svarar på

En taxiförare, mitt i ett pass: *"var finns det folk som behöver taxi nu,
varför tror ni det, och är det värt att köra dit?"*

Affärsmodellen är B2B: taxibolag betalar en Stripe-prenumeration per
**billicens** (en registrerad bil med ett baslän). Förare bjuds in med e-post
av företagets administratör, väljer lösenord via länken i mejlet och loggar in i
appen med e-post och lösenord -- samma inloggning som ägare och kontor
(2026-10-04). Bolagskoden ger inte längre åtkomst, den skickar en ansökan. Ingen App Store-prenumeration, ingen IAP.
**Appen säljer ingenting**: inga priser, köpknappar eller betallänkar. Nya
kunder registrerar sig i appen och får ett kortfritt prov; betalning sker
utanför appen (säljare, faktura, kundportalen på webben). Skälet och reglerna:
`docs/fleet-abonnemang.md` §9c. Texterna om medlemskap bor på ett ställe i
appen, `taxitips-app/lib/membership_copy.dart` (neutral text, ingen länk, och
serverns betalningsmeddelanden visas aldrig rakt av); `test/membership_copy_test.dart`
vaktar att inga köpvägar, priser eller nya `launchUrl` smyger in.

## 2. Var koden ligger

```
taxitips-backend/   Django. Hämtning, klassificering, poängsättning, förar-API, kundlivscykel. Tyngdpunkten.
taxitips-app/       Flutter. Förarappen (iOS/Android) plus adminläge.
taxitips-api/       Supabase (auth, bolag, enheter, Stripe) + den GAMLA Node-workern.
taxitips-web/       Marknadssajt + admin/bolagsportal.
taxitips-pipeline-viz/  Läsvy över hela pipelinen på localhost:4000. Tänkverktyg, inte produkt.
docs/               Mätningar och research. Se §5.
```

**Node-workern (`taxitips-api/worker`) pensioneras.** All pipelinelogik är
portad till Django. Rör den inte utan skäl; den finns kvar för jämförelse.

## 3. Dataflödet, hela vägen

```
sju källor          → source_events → klassificering → poängsättning → opportunities → /api/alerts → appen
(Trafikverket järnväg,  (rå payload)   taxi_relevance    scoring.py        (tipset)      core/api.py
 Trafikverket väg,                     text_scoring      flight_scoring.py
 SL, Västtrafik,                       mode.py           thresholds.py
 Trafiklab, SMHI,                                        compensation.py
 Swedavia flyg)                                          alternatives.py
```

Swedavia är den enda källan som inte rapporterar en störning: den räknar
ankomster. Enheten är därför ett 30-minutersfönster per flygplats, inte ett
flyg, och klassificeringen sker i `core/flight_scoring.py` i stället för i
text_scoring-kedjan. Se `docs/data-sources.md` för varför `DEL` inte betyder
"försenad".

Nyckelmoduler i `taxitips-backend/core/`:

| Fil | Ansvar |
|---|---|
| `sources/*.py` | En adapter per källa. Normaliserar till EN gemensam larmform. |
| `taxi_relevance.py` | Är det här taxirelevant alls? Ger score/level/places. |
| `text_scoring.py` | Färdsättsmedveten allvarlighetsgrad (tier) för textkällor. |
| `scoring.py` | Järnvägens strukturella klassificerare (nästa avgång, sista avgången). |
| `thresholds.py` | **Alla tröskelvärden.** 50, 150 km, 24 h. Ändra här, ingen annanstans. |
| `alternatives.py` | "Vad gör resenären i stället?" — nästa avgång + ersättningstrafik. |
| `compensation.py` | Lagstadgad förseningsersättning per län. |
| `coverage.py` | Vilka län vi hämtar från, och varför inte de andra. |
| `health.py` | Bokför varje hämtning i `SourceStatus`. |
| `api.py` | Förar-API:t. `feed_for()` är urvalslogiken. `/api/alerts/history?hours=` (1–48 h, högst 500) delar grind, län och kategorilås med flödet (`_shown_tips`, `_FeedArea`, `_request_area`). |
| `entitlement.py` | **Enda ingången till allt skyddat.** Delegerar till `fleet/access.py`. |
| `repository.py` | Rå SQL-upsert. Läs kommentaren om `notified_at` innan du rör den. |

Kundlivscykeln i `taxitips-backend/fleet/`:

| Fil | Ansvar |
|---|---|
| `access.py` | **Åtkomstkontrollen.** Sex frågor per begäran, svaret bär alltid skälet. Spärrar prövas först. |
| `accounts.py` | Spärrar (företag, konto, e-post) och kontokatalogen. |
| `registration.py` | Självregistrering från appen: BankID + kortfritt prov, ingen betalning. `accountKind: private` = förare utan eget företag (kontot får BankID-namnet, inget företagsnamn eller org.nr). |
| `company_details.py` | Kundens uppgifter, organisationsnumret första gången, och **kundtypen**: `customer_kind=private` = BankID-legitimerad privatperson utan företag. Inget org.nr, bara kort, pris inkl. moms, 14 dagars ångerrätt (`startNow` krävs före betalning, `angerratt.html`). |
| `stripe_sync.py` (kassan) | Inga låsta betalsätt: Stripe visar det som är påslaget i kontot (kort med Apple Pay/Google Pay, Klarna om det slås på; Swish går inte för abonnemang). `checkout_texts` = svenska + pris/uppsägning ovanför knappen. Betalsätten i klartext för mejl/sms/betalsida: `FLEET_PAYMENT_METHODS_TEXT`. |
| `pricing.py` | **Enda prismotorn.** Heltal ören, volymnivå, introduktion, proportionering, moms. |
| `pairing.py` | Engångskod -> godkänd telefon. Hashade hemligheter. Spärr. `approve_device` är det enda stället en telefon godkänns. |
| `driver_invites.py` | E-postinbjudan -> förarens inloggning -> samma godkännande. `auth_admin.py` tar fram länken via Supabase Auths admin-API. |
| `sessions.py` | Skiftbyte. En telefon per licens, en bil per telefon -- via databasen. |
| `licensing.py` | Bilar, licenser, länsrättigheter, bilbyten. |
| `orders.py` | Beställningar, minskningar, uppsägning, betalningsfrist. |
| `webhook_events.py` | Stripe -> rättigheter. Ordning, dubbletter, gamla fakturor. |
| `roles.py` | Behörigheter och tvåfaktorskravet. |
| `risk.py` | Riskgränser. Blockerar nästa ändring, aldrig åtkomsten. |
| `push_gate.py` | Mottagarkontroll strax före sändning. |
| `account_deletion.py` | "Radera mitt konto" i appen (Apple 5.1.1(v)): ägarens konto eller förarens telefon + förarkonto. Vägrar bara enda ägaren med ett medlemskap som förnyas. |
| `client_activity.py` | Senaste inloggning, appversion och telefon per konto/telefon, och appens/serverns fel. Vad som lagras och hur länge: `docs/loggning.md`. |

## 4. Kör lokalt

```bash
colima start
cd taxitips-api && supabase start                       # Postgres på 54322
cd ../taxitips-backend && ./.venv/bin/python manage.py runserver 8000
cd ../taxitips-pipeline-viz && VIZ_BACKEND=http://127.0.0.1:8000 node server.js   # http://localhost:4000
cd ../taxitips-app && flutter run --dart-define=API_BASE_URL=http://127.0.0.1:8000
```

I Chrome: lägg till `-d chrome --web-port 5180` plus
`--dart-define=SUPABASE_URL=http://127.0.0.1:54321` och
`--dart-define=SUPABASE_ANON_KEY=<PUBLISHABLE_KEY ur supabase status>`.
Konton, bolag och prenumerationer fylls av
`manage.py seed_local_demo --service-key <supabase service_role>`: tre bolag
(trial, betalande, uppsagt), fem konton, sex förartokens. Det uppsagda
bolaget finns för att "obetalt" och "pipelinen hittade inget" annars ser
identiska ut på skärmen. Exakta kommandon och inloggningar i `DEV.md`.

Fyll databasen (en källa per kommando):

```bash
cd taxitips-backend
./.venv/bin/python manage.py poll_rail
./.venv/bin/python manage.py poll_road
./.venv/bin/python manage.py poll_sl --skip-sites
./.venv/bin/python manage.py poll_vasttrafik --skip-sites
./.venv/bin/python manage.py poll_trafiklab
./.venv/bin/python manage.py poll_flights --force   # --force förbigår kvotkadensen
./.venv/bin/python manage.py run_ais_stream         # färjor: långlivad WebSocket, Ctrl-C för att stoppa
./.venv/bin/python manage.py poll_events            # evenemang (Ticketmaster), hela Sverige
# PredictHQ sparas bara med en rättighetsreferens till ett skriftligt avtal (events/rights.py,
# EVENTS_PREDICTHQ_STORE + _STORE_REFERENCE). Utan den: live i pipeline-sidan, bara med DEBUG.
# /api/events visar bara källor med referens för visning i appen (EVENTS_*_APP_REFERENCE).
```

`run_ais_stream` är ingen engångshämtning utan en lyssnare (AISStream.io). Den
kräver `migrate maritime` och `AISSTREAM_API_KEY`, stöder `--duration N`,
`--dry-run` och `-v 2`, och körs i produktion som egen Coolify-tjänst med
`APP_ROLE=ais` -- en instans, se kommandots docstring.

`run_ais_pilot` är P1-piloten för Visby och Värtahamnen: registrets färjor
(`maritime/register.py`, bara fartyg som setts i AIS) följs hela vägen in och får en
förutsagd kajtid (`berth_eta`, med grund: sträcka/fart eller fartygets AIS-ETA, aldrig
en blandning) och ett separat iland-fönster. Varje anlöp sparas i `ferry_calls` med
förutsagd mot faktisk kajtid. En egen filtrerad anslutning (`FiltersShipMMSI`) --
räkna anslutningarna över alla miljöer, AISStream tillåter tre per konto och IP:

```bash
./.venv/bin/python manage.py run_ais_pilot --duration 900   # --dry-run skriver inga tips
```

`run_ais_stream` lyssnar på inseglingsområdena till 17 passagerarhamnar (`maritime/ports.py`);
ankomsten avgörs i hamnrutan, och hamnar med `tips=False` visas bara på kartan. Färjor på väg in
visas live i pipeline-sidans avsnitt 2c (`/api/pipeline/ferries`, bara med DEBUG,
`maritime/approach.py`).
I appen: `/api/ferries` (förarens område, samma behörighet som flödet; `rows` bär beslutsfälten kindLabel/kindDetail, scheduledAt/delayMinutes, confirmed, operator, route, departedFrom/At, international, sameTerminalSoon och terminalNote -- se `maritime/views.ferry_rows`, aldrig hamnregistrets `note` med passagerarsiffror) och `/api/events`
(län och kommuner, `from`/`to` upp till 120 dagar, `dayCounts` per dag; förhandsvisning bara med
DEBUG och `EVENTS_APP_PREVIEW=1`). Appens sida: `lib/screens/events_screen.dart`.

Färjornas tidtabell (GTFS Sverige 3, planerad tid, ingen realtid för färjorna):
`manage.py import_ferry_timetable --zip <sweden.zip> [--download] [--days 2]`. `--download` räknas
mot 50 hämtningar/månad per nyckel och vägrar inom 20 h; inte schemalagt än. Turerna kopplas till AIS i
`maritime/voyages.py` och visas på pipeline-vyns egen sida `http://localhost:4000/farjor`. Ankomsterna för
taxiföraren görs i `maritime/relevance.py` och ligger överst på sidan: allt som är en känd ankomst visas,
med sort (stor färja, pendelfärja, öbåt, pendelbåt, rundtur, vägfärja) och kännetecken, och föraren
filtrerar. Bara dubbletter, sådant utanför tidsfönstret och fartyg vid kaj utan sedd ankomst tas bort. Importen räknar också `stop_has_road` (buss, spårvagn eller tåg inom 600 m);
efter en ändring av regeln behöver importen köras om ur samma zip.

**Appens språk (2026-11-22): svenska, engelska och arabiska.** Appen följer
telefonens språk om den finns på det, annars svenska; användaren kan välja själv
överst i Inställningar och med jordglobsknappen på välkomstskärmen
(`lib/widgets/language_picker.dart`, valet sparas som `tt_locale`). Texterna skrivs i
`taxitips-app/lib/l10n/parts/<fil>.json` med alla tre språken bredvid varandra, slås
ihop med `python3 tool/build_arb.py` och genereras med `flutter gen-l10n`. I koden:
den globala `tr` (lib/l10n/l10n.dart), aldrig `AppLocalizations.of(context)`; utan
app är `tr` svenska, så testerna jämför fortfarande mot svensk text. Arabiska ritas
höger till vänster (använd `EdgeInsetsDirectional`, `AlignmentDirectional` m.fl.) och
med västerländska siffror. Tester börjar alltid på svenska
(`test/flutter_test_config.dart`). Inte översatt än: kartförklaringen
(`map_legend_sheet.dart`), push-bannern och `settings_ui.dart` -- och allt som
servern skriver (tipsens rader, notiser, BankID-statustexter, felmeddelanden, mejl). Översättningarna bör läsas av någon
med arabiska som modersmål före lansering.

Förarkartan i appen (ombyggd 2026-09-21, för förare med begränsad svenska):

* **En sanning för typ och styrka: `lib/signal_kinds.dart`.** Kategori (Tåg & buss, Väg, Flyg,
  Färja, Event) ger ikonen, styrkan ger färg, storlek och ett ord. Samma par på kartan, i
  listan, i detaljvyn, i filtret och i förklaringen (`?`-knappen, `map_legend_sheet.dart`).
  Väghinder har egen skala och egen form (triangel, rött = olycka/avstängt) så att de aldrig
  läses som en körning; styrkefiltret gäller inte dem.
* **Kategoriraden** (`category_bar.dart`) överst styr både kartan och listan: Alla, en
  kategori, eller Följer. Ersätter de gamla flikarna i bottenpanelen.
* **Kartan** (`signal_map.dart`): flutter_map + CARTO Voyager, ljus och ofiltrerad (en mörk
  variant upplevdes som för mörk i bilen). Nyckeln `CARTO_KEY` skickas in vid bygget och
  checkas aldrig in -- repot är publikt. Utan nyckel ritas Esri World Street Map; CARTO
  utan nyckel stämplar "API KEY REQUIRED" över varje ruta. Klustrar under zoom 15;
  väghinder klustras för sig. Första GPS-positionen flyttar kartan till föraren.
* **Releasebygget** läser alla inställningar ur `taxitips-app/dart_defines.local.json`
  (git-ignorerad; API_BASE_URL, SUPABASE_URL, SUPABASE_ANON_KEY, CARTO_KEY):
  `flutter build apk --release --dart-define-from-file=dart_defines.local.json`.
* **Licensens län gäller överallt**: tips, väghändelser, evenemang, färjor och
  notisinställningarna (`request_area`/`area_blocked` i `core/api.py`). Länsväljaren i appen
  visar bara licensens län. Förarens val får smalna av, aldrig vidga.
* **Väg visar bara trafikolyckor** (beslut 2026-09-21, `thresholds.ROAD_SHOWN_CONDITIONS`).
  `core/text_scoring.road_tier` klassar ändå alla väghändelser (olycka, avstängd, kö, hinder
  på huvudled, stor störning på huvudled, övrigt) och villkoret står i `rule_id`
  (`road.<nivå>.<villkor>`), så att varje dold händelse går att förklara i pipeline-vyn.
  Urvalet görs i SQL i `feed_for`. En Trafikverket-situation med flera avvikelser visas en
  gång. Ett väghinder har inget "Kör dit" och ingen "Fick körning?".
* **Notisregler per förare** (`core/notify.decide`): kategorier, lägsta nivå (alla / medel+ /
  bara starka) och paus i högst 24 h, satt på serverns klocka. Skälen `paused`,
  `category_off:<kategori>` och `below_level` i `REASONS`. Sedan 2026-10-04 också
  tysta timmar (`quietHours`, svensk tid, prövas även strax före sändningen), eget tak
  per timme (`maxPerHour`) och **svagare tips** som eget val (`weak`, av som standard:
  tips under golvet men aldrig Övrigt, avslutat eller med ersättningstrafik, högst
  `NOTIFY_WEAK_MAX_PER_HOUR` i timmen, rör inte `notified_at`). Färdiga lägen
  (Rekommenderat, Bara de starkaste, Allt i mina län, Tyst) och valideringen för alla
  tre skrivvägar: `core/notify_prefs.py`. Kundens admin ändrar per telefon och sätter
  företagets standard för nya telefoner i portalen (`/api/fleet/notify-settings`,
  `fleet/notify_settings.py`, tabellen `fleet_company_notify_default`, migration
  `fleet/0022`); personalen samma sak på kundsidan (`fleet/admin_notify.py`, loggas).
* **Favoriternas `owner_key` är `device:<uuid>`**, aldrig telefonens råa token (migration
  `core/0025`).
* **Kör dit** (`navigation.dart`) öppnar telefonens navigering (`google.navigation:` på
  Android, Apple Kartor på iPhone). Appen har ingen egen ruttplanering.
* **Tipsbladet** (`widgets/tip_sheet.dart`, `TipSheetBody`) följer förarens frågor i ordning:
  vad och var, hur bråttom, värt att köra dit, vad gör jag nu, mer om tipset. "Kör dit" och
  "Spara" ligger fast i nederkanten; "Hur gick det?" och "Rapportera" direkt efter beslutet.
  Övrigt (`minor`/`severity_tier: ignore`), avslutade tips och väghändelser får ingen styrka och
  ingen "värt att köra"-del; ett avslutat tips har ingen "Kör dit"-huvudknapp. Ersättningen
  skrivs "kan få taxin betald" (`compensationSentence`), aldrig "har rätt till".
  `test/tip_sheet_test.dart` vaktar ordningen och särfallen.
* **Följ**: tips på servern (`OpportunityFavorite`), evenemang på telefonen
  (`followed_events.dart`, en kopia per evenemang, rensas dagen efter).
* **Google-kartan med trafiklager** (`google_signal_map.dart`) är förvald på Android:
  samma symboler och gruppering som flutter_map-kartan (widgetarna renderas till bilder)
  plus Googles trafiklager. Kräver `"GOOGLE_MAPS": "true"` i `dart_defines.local.json`
  och nyckeln i `android/maps.properties` (`MAPS_API_KEY=…`, git-ignorerad; local.properties
  skrivs om av Flutter). Nyckeln är begränsad till paketet och upload-nyckelns SHA-1
  `A8:70:…:C1:F3`; en Play-signerad version behöver Play-signeringsnyckelns SHA-1 också.
  iOS-nyckeln ligger i `ios/Flutter/Maps.xcconfig` (git-ignorerad) men iPhone använder
  än så länge flutter_map. Utan flaggan eller nyckeln ritas flutter_map som förut.

Pipeline-vyn (localhost:4000) har en sida per tjänst: `/tag`, `/kollektivtrafik`, `/vag`, `/flyg`,
`/farjor`, `/evenemang`, `/vader`, och en översikt på `/`. Varje sida visar källorna och deras
färskhet, analysstegen med filen där de bor, hur mycket som är kvar efter varje steg, sorterna och
poängreglerna, och vad föraren får (notis och lista, bara listan, visas inte) med varför. Ett tips
öppnar hela kedjan: rådatan, tolkningen, poängen och notisbeslutet. Data från
`/api/pipeline/services`, `/api/pipeline/service/<tjänst>` och `/api/pipeline/tip/<id>`
(`core/service_view.py`), bara med DEBUG som `/api/pipeline`. Den gamla helsidan ligger på `/system`.

`--duration` räknas på väggklockan: en Mac som sover stoppar den monotona klockan,
och en körning på 3,5 h pågick annars i elva.

Kombinationslagret (`combine_signals`, var 60:e sekund i beat, `core/combine.py`) visar
samma störning från två källor som en rad och förstärker knutpunkter och ankomster i
listan, inte i notiserna. "I tjänst" (`/api/presence`, `core/presence.py`) sparar en
ruta på ungefär 5 km i 30 minuter och ersätter då körområdet i notisbeslutet; ingen
historik, ingen bakgrundsplats. `manage.py calibration_report` ställer feedback,
utkorg och AIS-anlöp mot utfall och flyttar inga trösklar.

`poll_rail` hämtar störda avgångar och avgångarna vid drabbade stationer sida för sida
(`complete` och `cancelled_trains` i `source_status.detail`). För inställda tåg utan
ersättning frågar den ResRobot (`RESROBOT_API_KEY`, `core/sources/resrobot.py`) efter nästa
resa mot samma slutstation: högst 20 anrop per runda och 25 000 per månad.

Förarflödet (`/api/alerts`) delas i 20 s mellan förare med samma filter och avrundade
position (`core/api.shared_feed`). En instans använder minnescache; flera repliker
sätter `CACHE_REDIS_URL` så att de delar den.

Alla stöder `--dry-run`. Utan `--skip-sites` uppdateras hållplatsregistret
(~18 000 rader, tar en stund). Kör det efter `supabase db reset`.

Notiser testas utan Firebase-nyckel:

```bash
./.venv/bin/python manage.py push_cycle --dry-run    # visar besluten, rör inget
./.venv/bin/python manage.py push_cycle --simulate   # skriver push_delivery, skickar inget
```

`--dry-run` skriver ut varje kandidat med skälet den föll på
(`no_area`, `outside_area`, `unplaced_tip`, `type_off:…` -- alla i `core/notify.REASONS`) och är
det snabbaste svaret på "varför fick föraren ingen notis?". `--simulate` kör
samma beslut men skriver `push_delivery` och `notified_at` på riktigt, så
appens notishistorik går att fylla utan att någon telefon väcks. Riktig
sändning kräver `FIREBASE_SERVICE_ACCOUNT_JSON` i `.env`; utan den svarar
sändsteget `skipped: no_service_account` i stället för att kasta.

**På en riktig telefon** måste Django lyssna utåt och appen peka på LAN-IP:n
— `127.0.0.1` är telefonen själv:

```bash
./.venv/bin/python manage.py runserver 0.0.0.0:8001      # inte bara 127.0.0.1
cd ../taxitips-app && flutter run -d <enhet> \
  --dart-define=API_BASE_URL=http://<macens-ip>:8001 \
  --dart-define=SUPABASE_URL=http://<macens-ip>:54321 \
  --dart-define=SUPABASE_ANON_KEY=<PUBLISHABLE_KEY>
```

Android blockerar okrypterad HTTP sedan API 28. `src/debug/AndroidManifest.xml`
tillåter den för debugbyggen — utan det dör anropen i plattformslagret innan
appens egna felmeddelanden hinner formuleras, och symptomet blir "inga
störningar just nu" i stället för ett nätverksfel.

Prenumerationer testas utan Stripe-konto:
`manage.py simulate_stripe_event --company "Malmö Taxi AB" --type
customer.subscription.updated --status past_due` bygger och signerar en
riktig event-payload mot den lokala webhooken. `.mcp.json` registrerar
dessutom Supabase CLI:s egen MCP-server (`supabase-local`) mot den lokala
instansen — inte att förväxla med `taxitips-selfhosted`, som är produktion.

**Pipelinen på riktigt, med Redis, worker och beat.** `.env` har
`CELERY_TASK_ALWAYS_EAGER=1` för testerna, och då kör beat varje task själv i
stället för att lägga den i kön -- sätt 0 i skalet (skalets värde vinner över `.env`):

```bash
cd taxitips-backend && docker compose up -d redis
export CELERY_TASK_ALWAYS_EAGER=0
# Inga riktiga notiser till testtelefoner, ingen Genkit, ingen gallring av lokal data:
export TAXITIPS_BEAT_DISABLE=push-cycle,review-uncertain,poll-events,poll-flights,purge-old
./.venv/bin/celery -A config worker -l info --concurrency=2
./.venv/bin/celery -A config beat -l info -s /tmp/celerybeat-schedule
curl -s localhost:8000/health/pipeline        # 503 tills hjärtslag och kärnkällor är färska
./.venv/bin/python manage.py check_pipeline   # samma kontroll som exit-kod
```

Körområden: `manage.py backfill_areas` fyller i län på befintliga tips och
`manage.py report_area_prefs` visar hur sparade notisinställningar blir län
(läser bara). Utan körområde skickas ingen notis (`no_area`).

Drift inför lansering: backup och återställningsprov i `ops/backup/README.md`,
Stripe-webhookens scenarier i `ops/stripe/webhook_scenarios.py`, lasttest i
`ops/loadtest/feed_load.py`, och läget i `docs/lansering-p0.md`.

**Adminwebben** (`taxitips.se/admin`, `fleet/admin_api.py`): kunder, abonnemang,
notiser, evenemang och riskgranskningar över ALLA bolag. Kräver en aktiv rad i
`fleet_staff_role` -- en kunds roll i `company_members` ger ingenting där, hur hög
den än är. `support` läser, `sales` säljer (företag, paket, prov, kuponger,
förare, betallänkar, uppsägning till periodens slut), `platform_admin` gör allt
och ensam det som ger åtkomst utan betalning (kuponger, avsluta direkt). **All
betalning går genom Stripe** (kort eller Stripe-faktura); "betalas senare" och
"markera betald utanför Stripe" är borttagna 2026-09-26. Säljflödet: `docs/fleet-abonnemang.md` §9b. Spärrar av
företag, konton och e-postadresser, personalroller och egna evenemang
(manuellt eller CSV/JSON): §9d. Adminwebben (omgjord 2026-11-22): menyn är EN
lista i `src/admin/nav.js` -- grupperna Kunder, Sälj, Support, Appen, Statistik,
Drift och Personal längst ner, inget hopfällt "Mer" -- och samma lista driver
snabbsökningen (⌘K/Ctrl+K, `src/admin/palette.js`: sidor, kunder och konton).
Vyn står i adressen (`?vy=…`, `?kund=…&flik=…`, `?vy=konton&konto=…`), så
bakåtknapp, omladdning och delade länkar fungerar. **Hem** är att-göra-listan
plus genvägar och nyckeltal. Kundsidan har sex flikar som byts utan omhämtning:
**Översikt** (tidslinje, Nästa steg, läget i fyra rutor, CRM), Platser,
Betalning (priset räknas av sig självt; allt utanför det vanliga flödet --
rabatt, gratis plats, extra dagar utan Stripe, plats utan betallänk, avsluta
provet/allt -- samlat under **Undantag** sist), Inloggningar,
Företaget (behörighet, uppgifter, Bolagsverket, stäng av/arkivera/radera) och
Historik. Gamla del-/fliknamn översätts av `kundTab`; Hem och Kunder länkar till
rätt flik. "Nästa steg" har en huvudknapp; resten ligger under "Fler åtgärder".
Kvitton och fel visas som en ruta längst ner (syns i telefonen). Frågor och
bekräftelser går genom `src/admin/dialog.js` (`ask`/`sure`/`choose`), aldrig
webbläsarens prompt()/confirm(): första stycket blir rubrik, sista stycket som
slutar med ":" blir fältets etikett, "(obligatoriskt)"/"Skriv varför" gör fältet
obligatoriskt och knappen får frågans verb.
Under 900 px fälls menyn ut från vänster och kundsidans flikrad står kvar överst. Reglerna för vad som är klart bor
på ett ställe (`src/admin/views.js`, `attention`/`issues`/`nextStep`). Grundaren
(`bbf6ca6c-…`) är platform_admin. Konton skapade med Google har inget lösenord
och Google-inloggning är inte konfigurerad i produktionens Supabase Auth, så
adminwebben loggar in med en e-postlänk.

**Butiksrelease** (2026-10-04): `docs/release-checklist.md` -- vad som är klart
(Android-/iOS-konfiguration, privacy manifest, push-rättighet, radering i appen,
inga köp), vad ägaren gör i Play Console, App Store Connect och Firebase, och hur
man bygger. `taxitips-app/test/release_config_test.dart` vaktar konfigurationen.

**Mejl och inbjudningar** (2026-10-03, `docs/auth-mejl.md`): alla mejl har samma
layout (`fleet/email_layout.py`). Utkorgen skickar HTML + text. Supabase Auth-mallarna
genereras med `manage.py build_auth_email_templates` till `taxitips-web/public/email/`
och pekas ut med `GOTRUE_MAILER_TEMPLATES_*` på auth-tjänsten. Inbjudan till portalen
mejlas av servern (`sales.invite_owner`): admin bjuder in ägaren, och ägaren bjuder in
kollegor (`/api/fleet/members`, rollerna `fleet_admin`/`finance`).

**Förarinbjudan med e-post** (2026-10-01, `fleet/driver_invites.py`): ägaren
bjuder in förarens e-post per bil (portalen "Bilar och telefoner", appens bilblad),
föraren väljer lösenord på `taxitips.se/forare` och loggar in i appen med
**Logga in** (e-post och lösenord) -- då kopplas telefonen. Kräver
`SUPABASE_SERVICE_ROLE_KEY` på backenden (för `generate_link`) och att
`taxitips.se/forare` godtas som redirect av Supabase Auth; utan nyckeln hänvisar
mejlet till "Glömt lösenord?". Inloggning med kod i mejlet (`fleet/driver_login.py`)
finns bara kvar för äldre appar. Detaljer:
`docs/fleet-abonnemang.md` §3.

**Länbyten och massinbjudan** (2026-10-03): en bil får byta län högst två
gånger per kalendermånad, även under provet (`fleet/county_changes.py`, tabellerna
`fleet_county_change`/`fleet_county_change_grant`, migration `fleet/0021`). Felet är
`county_change_limit`, läget `countyChanges` per bil, och support ger ett extra byte
med `POST /api/admin/licenses/<id>/allow-county-change`. Stora bolag bjuder in
förare i klump: `POST /api/fleet/driver-invites/bulk`. Detaljer:
`docs/fleet-abonnemang.md` §3 och §8.

**Supportchatten** (`fleet/support.py`, 2026-09-26): användare skriver i appen
(Inställningar -> Chatta med support), personalen svarar under **Support** i
adminwebben. Bara text. En konversation per användare: kontot om appen är
inloggad, annars förartelefonen -- aldrig per bolag, så att förare inte läser
varandras frågor. Varken betalning eller godkänd telefon krävs för att skriva;
ett spärrat konto får inte. Svaret blir en notis (`send_support_reply_push`,
förbi förarens notisfilter). Olästa räknas mot `customer_read_at`/`staff_read_at`,
inga räknare. Tabellerna är stängda för PostgREST (migration 0006).

**Provet** (2026-11-22): en månad (`trials.TRIAL_DAYS = 30`), EN bil, ett
län, och allt syns (`fleet/features.TRIAL_CATEGORIES = ALL_CATEGORIES`; låset
sitter kvar på servern i varje väg som lämnar ut data, om provet smalnas av
igen). Mellan 2026-09-29 och 2026-11-22 var provet 7 dagar och bara tåg och buss. Registreringen stoppar påhittade uppgifter (`fleet/signup_checks.py`:
svenskt mobilnummer, ett prov per nummer, riktigt personnummer, bolag som
Bolagsverket känner till) och flaggar resten för säljaren under **Uppföljning**
i adminwebben (`fleet/admin_followup.py`). Detaljer: `docs/fleet-abonnemang.md` §7, §9c.

**Registrering med BankID** (2026-11): appen börjar med BankID (samma proxy
och certifikat som Volontera, anropad från Django: `fleet/bankid.py`), sedan
e-post, lösenord, mobil och företagsnamn. Servern skapar ett bekräftat
Supabase-konto (`auth_admin.create_user`), företaget och provet direkt -- ingen
mejllänk, inget org.nr. En person = ett konto och ett prov (`pnr_key`, HMAC av
personnumret; klartext sparas aldrig). Org.nr fylls i i portalen före första
köpet (`company_details.set_org_number`, spärren `require_company_details`).
"Glömt lösenord eller bytt e-post? Använd BankID" finns i inloggningen för de
kontona. Env: `BANKID_PROXY_URL`, `BANKID_PROXY_SECRET`(+`_PREVIOUS`),
`BANKID_USE_PRODUCTION`, `BANKID_PNR_PEPPER`. Den gamla vägen
(`/api/fleet/register` + mejllänk) finns kvar för äldre appversioner.

**Varifrån och värvning** (2026-12-02, migration `fleet/0032`): båda
registreringsvägarna tar valfria `signupChannel` (`meta|mejl|kollega|appbutik|annat`,
okänt ignoreras), `signupDetail` (fritext, styrtecken bort, högst 300 tecken) och
`referralCode`; de sparas på `Trial` (`signup_channel`, `signup_detail`,
`referred_by_company_id`, alla nullbara). Värvningen (`fleet/referrals.py`,
tabellerna `fleet_referral_code`/`fleet_referral`): varje bolag har en kod på sex
tecken utan 0/O/1/I/L, `GET /api/fleet/referral` -> `{code, link, rewarded}`, länken
`taxitips.se/appen?ref=<kod>&utm_source=kollega`. Belöningen ges direkt vid
registreringen till BÅDA (30 dagar): kollegans prov via `trials.extend_trial`,
värvaren via `sales.apply_free_days` (samma tre fall som en kupong: Stripe flyttar
debiteringen, faktura förlänger perioden, annars tillfällig åtkomst -- ett slutat
prov får tillbaka sin plats i samma län). Bara när kollegan legitimerat sig med
BankID. Okänd/spärrad/arkiverad kod sparar ingenting; nekade rader sparas med skäl
`no_bankid`, `self_referral` (samma BankID-person bland värvarens medlemmar),
`referrer_limit` (tio belönade) eller `no_trial`. Ett bolag värvas en gång
(`referee_company_id` unik). En värvning kan aldrig fälla registreringen.

**Provets mejl** (2026-12-02, `fleet/nurture.py`, steg 5c i `fleet_tick`): mellan
välkomstmejlet och påminnelserna. Dag 2 `trial_nudge_missed` (appen oanvänd 24 h
och minst två pushade tips i länet senaste dygnet, annars inget mejl), dag 7
`trial_week` (alltid: tips och notiser i länet senaste veckan, ett exempel,
värvningskoden), dag 14 `trial_check_in` (oanvänd 5 dygn; ringer man
`OUTREACH_SENDER_PHONE`/`SUPPORT_PHONE`), och sju dygn efter ett prov som löpte ut
`trial_winback` (ny personlig `continue_link`, bara om bolaget inte betalar).
Bara prov med källa `self_signup`/`sales_invite`, aldrig granskningskontona
(`DEVICE_UNLIMITED_EMAILS`) eller spärrade/arkiverade bolag. En gång per steg och
prov (nyckel med provets id), högst ett per prov och dygn, 08-19 svensk tid,
fönster två dygn per steg. "Använd" = `ClientActivity.last_seen_at`. Välkomstmejlet
(`trial_started`) är omskrivet: kort, för den som kör själv, personlig länk i
stället för portalen, och värvningskoden. Alla dessa mejl är svenska, en
avskiljare (`notifications.SEPARATOR`), sedan arabiska ur `fleet/mail_texts_ar.py`
(egen fil för granskning; HTML-versionen sätter `dir="rtl"` på arabiska stycken).
Kategorierna, även `referral_rewarded`, ligger i `SERVICE_CATEGORIES`. Adminens
Uppföljning visar `signupChannel`, `signupDetail` och `referredBy`, och "Prov utan
aktivitet" räknar nu på `ClientActivity` i stället för körpass.

**Automatisk onboarding och mejl** (2026-09-27): registrering i appen (org.nr ->
Bolagsverket) -> kortfritt prov -> mejl tre dagar före och sista dygnet med pris
och länken `taxitips.se/portal#fortsatt` -> kortet "Fortsätt med provbilarna" i
kundportalen -> Stripes betalsida. Kunden har inget eget Stripe-konto; betalningen
sker aldrig i appen (§9c). Utkorgen skickas via Hostingers SMTP (`fleet/mailer.py`,
`FLEET_SMTP_USER`/`FLEET_SMTP_PASSWORD`, beat `fleet-outbox` varannan minut).
Tillfälliga fel tas om i två dygn; rader äldre än tre dygn skickas aldrig (utkorgen
fylldes i månader utan avsändare). SPF, DKIM och DMARC för taxitips.se finns redan.

**Driftfällor i produktion (2026-09-21):**

* **Push skickas från workern** (`taxitips-celery-worker`, beats `push-cycle`).
  Workern fick `FIREBASE_SERVICE_ACCOUNT_JSON` (base64) 2026-09-21 och den
  tillfälliga schemalagda uppgiften på `taxitips-backend` är borttagen. Lägg
  inte tillbaka den: två avsändare = dubbla notiser.
* **Färjor: egen app `taxitips-ais`** (`8x3hdgz1g5q8fa8dcoo4q5yn`, APP_ROLE=ais,
  ingen HTTP, EN instans). Den ansluter som rollen `taxitips_ais`
  (migration `20260921000002_ais_listener_role.sql`) -- inte som postgres --
  och får bara skriva fartyg, anlöp, sina tips och sin källstatus. Lösenordet
  finns bara i appens `DATABASE_URL` i Coolify. Tips ges bara för fartyg
  ≥ 100 m; skärgårdsbåtarna loggas som ankomster utan tips. Färjornas
  tidtabell (`import_ferry_timetable`) kräver `GTFS_SWEDEN3_STATIC_KEY`, som
  ännu saknas.
* **Evenemang i appen kommer från PredictHQ** (ägarbeslut 2026-09-21).
  Rättighetsreferensen i `EVENTS_PREDICTHQ_*_REFERENCE` säger det rakt ut:
  beslutet är ägarens, inget skriftligt avtal är registrerat. Ticketmaster och
  TheSportsDB lagras men visas inte. Nycklarna (PredictHQ, Ticketmaster,
  Swedavia, ResRobot) ligger på workern; web har PredictHQ-token och
  rättighetsflaggorna, eftersom evenemangslistan och pipeline-sidan körs där.
* **Produktionens Supabase saknar `supabase_migrations`.** `apply_migration`
  i MCP:n misslyckas; migrationer körs med `execute_sql` och ligger ändå som
  filer i `taxitips-api/supabase/migrations/`.
* **Coolify kapar schemalagda kommandon vid 255 tecken.** Längre SQL går via
  produktionens Supabase-MCP (`claude.ai taxitips mcp`), inte via `psql -c`.
* **`api.taxitips.se` har svarat 502** (Traefik når inte Kong) i perioder.
  Förarvägen går via `backend.taxitips.se` och påverkas inte.
* **`flutter build … | tail` ljuger om exitkoden.** Kontrollera flutters egen,
  annars installeras den gamla APK:n i tron att den är ny.

Testverktyg: `manage.py seed_test_company` (testbolag + anslutningskod, utan
Stripe) och `manage.py send_test_push --company "…"` (genom samma mottagargrind
som riktiga notiser, med skäl per telefon). `manage.py reset_phone_pairing --company "…"
[--stuck-on TEST01]` återställer ett testbolags telefoner till "inloggad
administratör, ingen telefon kopplad", så att "Kör bilen själv med den här
telefonen" kan provas igen; `--stuck-on` återskapar felet med ett annat bolags
bil kvar. Vägrar röra ett bolag som betalat.

Säljlistan → native CRM (adminwebbens CRM-flik, ingen Stripe-koppling):

```bash
cd taxitips-backend && ./.venv/bin/python manage.py import_sales_list \
  --path ../ops/crm/sales_list.json [--dry-run] [--limit N] [--skip-notes]
```

`ops/crm/` är gitignorerad (PII) och finns bara lokalt. Importen är
idempotent (matchar orgnr → twenty_id → namn) och fyller vid omkörning på
`CrmAccount.city`/`legal_form` samt sätter om taggarna län/segment/ICP/
ringordning/Taxiförbundet; avancerade säljsteg behålls. ~8 min för 3 677 rader.
Pipelinen (`GET /api/admin/crm/pipeline`) AND:ar `stage`, `q`, upprepade
`tag`, `city`, `form`, `phone=1`, `email=1`, sorterar med `sort`
(`updated|name|city|priority|stage`, `-` = fallande; svensk ICU-kollation
`sv-x-icu`) och pagineras med `limit`/`offset`. Svaret har `stageCounts`
för samma filter (flikarna) och kontots taggar per rad.

Säljutskick ur CRM (`fleet/outreach.py`, texterna i `fleet/outreach_templates.py`,
inkorgen i `fleet/outreach_inbox.py`): tre mejl i samma tråd till **juridiska
personer** med e-post. Enskilda firmor och okänd bolagsform kommer aldrig med
(marknadsföringslagen 19 §). Varje mejl är en rad i utkorgen med kategori
`outreach_1..3`; `CrmCampaignRecipient` håller steget och `CrmEmailSuppression`
spärrlistan (avregistrerad, studs, reklamspärr). Spärren gäller bara säljmejl,
aldrig `SERVICE_CATEGORIES`. Skickas från en egen brevlåda (`OUTREACH_SMTP_USER`/
`OUTREACH_SMTP_PASSWORD`, `OUTREACH_SENDER_NAME`) och bara med `OUTREACH_ENABLED=1`.
Takt: 15/dag, +10 var tredje sändningsdag upp till kampanjens tak, vardagar
08.30–15.30, högst tre per körning (beat `outreach-tick` var tionde minut).
Serien stannar på svar, avregistrering (`POST /api/crm/avregistrera/<token>`,
GET avregistrerar inte), studs, startat prov eller flyttad affär; kampanjen
pausar sig själv över 5 % studsar eller 3 % avregistreringar. `enroll` slår upp
mottagarens domän (MX, `dnspython`) och stryker dem som inte tar emot mejl.
HTML-versionen har knapp, tipskort och signatur men inga bilder, och mejl 1
har tre öppningsbilder som väljs per mottagare. Länken och knappen ("Hämta
appen") går till `taxitips.se/appen` (`taxitips-web/appen.html`), som skickar
iPhone till App Store och Android till Google Play och vid en dator visar båda
butikerna och en QR-kod; kontot skapas i appen, inte på webben. Webben måste
därför vara driftsatt före backend och worker när länken ändras. Tilltalet följer segmentet
(C = "du", B/D = "ni", A = "ni" + visning på tio minuter); hälsningen är
förnamn bara vid exakt för- och efternamn, annars bolagsnamnet. Språket gissas
aldrig ur namnet: alla får samma lätta svenska, och testerna håller varje mejl
under LIX 25, 14 ord per mening och 90 ord totalt. Adminwebben: CRM → Utskick,
och kortet Mejl på affären.

```bash
cd taxitips-backend && ./.venv/bin/python manage.py outreach preview
./.venv/bin/python manage.py outreach enroll --campaign <slug> --segments a --dry-run
./.venv/bin/python manage.py outreach test-send --to <din adress>
./.venv/bin/python manage.py outreach start --campaign <slug>   # status | pause | tick
```

CRM-uppgifter (`CrmTask`, `fleet/crm_tasks.py`): att göra med status
todo/doing/done, datum och ansvarig ur `StaffRole` (säljare/plattformsadmin),
kopplat till affär/konto/kontakt/TaxiTips-kund eller fristående. Översikten
`GET /api/admin/crm/tasks?assignee=me|all|none|<id>&status=open|todo|doing|done`
ger tidsfack (försenade/idag/7 dagar/utan datum) och en rad per säljare.
Anteckningar kan redigeras (`crm/notes/<id>/update`, tidigare text i
revisionsloggen `crm_note_edited`); kontakter läggs till, kopplas, görs till
huvudkontakt eller tas bort från kontot via `crm/deals/<id>/contacts…`.

Hur ett tips får poäng och betyg (kriterier per källa, betygets beslutslista,
notisregeln, kända svagheter): **`docs/betygsmetod.md`**. Kvaliteten på aktiva tips
prövas med `manage.py audit_tips [--hours 24] [--json] [--strict]` (rent läsande).

Kundlivscykeln (konton, billicenser, abonnemang): **`docs/fleet-abonnemang.md`**
-- datamodellen, affärsreglerna, utrullningsordningen och återställningen.
Utrullningen styrs av `FLEET_ENFORCE_LICENSES`, som är AV tills
`manage.py migrate_legacy_fleet` körts och kunderna informerats.

Tester — båda ska vara gröna innan något deployas:

```bash
cd taxitips-backend && CELERY_TASK_ALWAYS_EAGER=1 ./.venv/bin/python manage.py test   # 1016
cd taxitips-app && flutter test && flutter analyze                                     # 184
cd taxitips-web && npx vite build                                                      # index + portal + admin
```

`flutter analyze` är rent (kontrollerat 2026-09-14).

API-nycklar ligger i `taxitips-backend/.env` (ogitad). `.env.example`
listar alla och vad de gör.

## 5. Var sanningen finns

Läs dessa innan du gissar om en datakälla. De är mätta, inte antagna.

| Fil | Innehåll |
|---|---|
| `docs/api-field-inventory.md` | Sex källor, fält för fält, mätt ifyllnadsgrad, 19 förslag (tio genomförda). |
| `docs/transit-compensation-rules.md` | Ersättningsregler per län, ordagranna citat, källänkar, hämtdatum. |
| `docs/data-sources.md` | Endpoints, auth, kvoter, vilka operatörskoder som finns. |
| `taxitips-backend/schema/` | **Genererad** av `manage.py dump_truth`. Redigera aldrig för hand. |
| `TAXITIPS_STATUS.md` | Vad som faktiskt fungerar, med datum. §0 är nyast. **§7 är stale** — skriven mot den gamla Supabase/Node-arkitekturen; se §8 här i stället. |
| `taxitips-backend/core/notify.py` | Vem som väcks och varför. Grindarna i ordning, med mätningen bakom varje. |

Kör `manage.py dump_truth` efter varje migration och checka in resultatet.
`schema/functions.sql` finns för att `get_smart_alerts` är omdefinierad sju
gånger i migrationsmappen — filen visar vilken version som gäller.

Båda vyerna finns också på **http://localhost:4000** (avsnitt 6c, 14 och 15),
renderade från samma filer.

## 6. Invarianter — bryt inte dessa

Var och en av dem är skriven efter att ha gått sönder på riktigt.

1. **`notified_at` skrivs BARA av push-steget.** Djangos `save()` skriver
   hela raden och skulle nolla fältet varje pollcykel → varje förare får
   samma notis varje minut. Skriv tips via `repository.upsert_opportunities()`,
   aldrig `.save()`. Vaktas av `test_notified_at_survives_upsert`.
2. **Vi hittar aldrig på ett alternativ eller en koordinat.** En förare som
   kör till en perrong där ersättningsbussen redan står gör en bomresa. Tomt
   fält kostar ingenting. Samma sak för `cap_per_person`: nio huvudmän
   skriver inte ut om taket gäller per resenär, och då säger appen inget.
3. **Vägtipsen är kapade till 15 poäng och ligger i `context`, inte i
   tipslistan.** En kö försenar dem som redan sitter i bil. Mätt: 129
   vägrader mot 5 kollektivtrafiktips i Skåne. Och bara olyckor når
   föraren (`ROAD_SHOWN_CONDITIONS`). Matcha aldrig "avstäng" eller "kö" som
   delsträng: båda finns i "Körfältsavstängningar", och 546 planerade
   körfältsavstängningar blev röda "Stopp".
4. **`is_last_departure` sätts aldrig av en textkälla.** SL:s
   departures-endpoint svarar bara för ett fönster framåt; "inga fler
   avgångar" betyder "inga inom två timmar", inte "sista turen idag".
5. **`region` är NULL, aldrig tom sträng, när marknaden är okänd.**
   `feed_for()` gör `coalesce(region,'skane')` för tips utan koordinat — en
   tom sträng hade matchat ingen marknad och tipset försvunnit tyst.
6. **Entitlement har TVÅ vägar**: förartoken och inloggad ägare via
   Supabase-JWT. Att bara ta med den första låser ute varje ägare utan parad
   enhet, och det ser ut precis som "inga störningar just nu". JWT:n kan vara
   **ES256** (moderna Supabase-projekt signerar asymmetriskt med en roterande
   nyckel från JWKS) eller HS256 mot den delade hemligheten -- stödet för
   bara det senare släppte igenom noll inloggade ägare.
7. **Tröskelvärden bor i `thresholds.py`.** Talet 50 fanns i fyra kopior i
   tre språk. `severity_labels.dart` har en kvar, som dokumenterad fallback
   för cachead data utan `level`. Lägg inte till en femte.
8. **Migrationer följer expand → migrate → contract.** Aldrig destruktivt i
   samma deploy som koden som slutar använda kolumnen. `pg_dump` före
   migration mot produktion, alltid.
9. **AI:n läser fakta, reglerna sätter poängen.** All AI går genom
   `core/ai_client.py`, som har avstängning (`TAXITIPS_AI=off`), låsta modeller,
   minut-, dygns- och månadstak och kostnadslogg (`ai_call`). Fel eller avstängd
   AI betyder att regelsvaret gäller.
   - **Granskningen** (`review_uncertain`, `confidence=low`) ber modellen om
     fakta (`core/tip_facts.TipFacts`). `classify_from_facts` räknar poängen med
     fritextreglernas konstanter. En höjning når högst `AI_RAISE_CAP` (under
     Stark), och en AI-höjning väcker aldrig ensam en telefon (`ai_adjusted_at`).
     På övriga tips gäller bara sänkning (`min(regel, modell)`, klämt i
     `RailAssessment.save()`).
   - **Grinden** (`core/ai_gate.py`) läser `*.ambiguous`-kandidater före notisen.
     Den får bara stoppa, och släpper igenom om AI:n inte svarar.
   - **Förarbeskedet** (`core/briefs.py`) kastas om det innehåller en siffra som
     inte finns i tipset.
   - **Nattrapporten** (`core/quality_report.py`): koden räknar och AI:n
     sammanfattar. Förslagen ändrar ingenting.
   - **Mät före och efter varje prompt- eller modelländring** med
     `manage.py eval_ai` mot `core/fixtures/golden_tips.jsonl`.
10. **Ett tips ska alltid gå att förklara**: vilka `source_event_ids`,
    vilken regel, vilken konfidens.
11. **`notify_worthy` är den riktiga notisgrinden, inte en poänggräns.**
    Fältet sa tidigare bara "över 50", så ett kort kunde lova en notis som
    aldrig kom. Det speglar nu hela beslutet i `core/notify.py` — typ,
    poäng och `has_alternative`. Ändrar du grindarna, ändra fältet i samma
    commit, annars ljuger appen igen.
12. **Notiser tystas när källan själv skrivit ut ersättningstrafik.**
    `has_alternative=True` betyder att bussen redan går. Mätt: 6 av 14
    push-kandidater. Kortet ligger kvar i listan — det är bara väckningen
    som uteblir, eftersom en bomresa mitt i natten kostar mer än en missad
    notis. Samma resonemang som invariant 2.
13. **Favoriter filtreras aldrig.** De skickas i en egen lista vid sidan av
    flödet och passerar varken marknadsradie, filter eller sluttid. Ett
    tips föraren aktivt sparat ska inte kunna gömmas av ett filter som
    ligger kvar sedan förra passet. `PushDelivery` bär dessutom en
    ögonblicksbild, så notishistoriken överlever `purge_old` efter sju
    dygn.
14. **Länsfiltret kan aldrig avgränsa tågtips.** Trafikverkets tågdata
    saknar länsfält, så de skrivs som `region="rail"` oavsett var
    stationen ligger. Utan avståndsgrinden i `within_reach()` väcktes en
    Malmöförare med "Skåne + järnväg" om Örnsköldsvik, 1 400 km bort, som
    appens egen lista aldrig visat. Notisvägen och listvägen måste hålla
    samma 150 km.
15. **Ett flygtips räknar ankomster, aldrig resenärer.** Swedavias svar bär
    varken flygplanstyp eller passagerarantal, så "tre plan ≈ 500 personer"
    vore påhittat — samma regel som håller GTFS-beläggning kategorisk.
    Nattpåslaget i `flight_scoring.py` är av samma skäl bara ett påslag:
    vi har ingen tidtabell för Arlanda Express eller flygbussarna och får
    därför aldrig skriva "sista tåget har gått" (invariant 2).
16. **En bolagskod är inte en credential.** `join_device()` delade ut en
    permanent enhetstoken ur en sexteckenskod som står på ett papper i
    fikarummet. Den är stängd (`20260920000001`). Telefoner godkänns av en
    administratör, för en bestämd bil, med en engångskod som gäller fem
    minuter eller en e-postinbjudan som löses in med förarens VERIFIERADE
    inloggning (adressen och kontot ur JWT:n, aldrig ur anropet). Båda går
    genom `pairing.approve_device`. Se `fleet/pairing.py`,
    `fleet/driver_invites.py`.
17. **En aktiv telefon per billicens, en aktiv bil per telefon** -- som
    partiella unika index i `fleet_vehicle_session`, inte som kontroller i
    Python. Två förare som trycker "Ta över" samtidigt läser båda innan
    någon skriver. En avslutad session återupplivas aldrig: `heartbeat()`
    rör bara en öppen rad, annars tar en gammal telefon tillbaka bilen genom
    en bakgrundsuppdatering. **En telefon hör till ett företag:** parkopplas
    den till ett annat släpps det gamla bolagets godkännanden och pass, och
    körområdet sätts till den nya bilens län (`fleet/pairing.py:redeem_code`).
    Annars körde telefonen vidare på förra bolagets bil och län (2026-09-26).
    **Kontobaserat medlemskap (2026-10):** samma regel finns nu också för KONTOT
    -- en öppen rad per konto i `fleet_membership_session`
    (`fleet/sessions.py:start_membership_session`). En andra telefon tar över;
    portalen tar aldrig en rad och begränsas därför inte. Medlemskapet är en
    `fleet_license` med `assignee_user_id` (tilldela ett konto i stället för en
    bil). Se `docs/fleet-abonnemang.md` §14.
    **Provet får sin egen plats:** efter registrering och bekräftad kod väljer
    kunden län i appen (`POST /api/fleet/memberships/trial`, idempotent), och
    platsen (en licens utan bil) tilldelas kontot med en gång -- under provet
    tilldelar ingen någon annan. Fler platser och andra konton hanteras i
    portalen (`src/portal/views.js`) och admin (`fleet/admin_api.py:
    assign_membership`), aldrig i appen. Appen bjuder aldrig in.
18. **Belopp räknas på servern, i heltal ören.** `fleet/pricing.py` är den
    enda prismotorn. En andra i klienten kan visa rätt när fakturan blir fel.
19. **Djangos tabeller nås aldrig via PostgREST.** Supabase ger varje ny
    tabell rättigheter till anon och authenticated. `fleet`-migrationen 0003
    tar tillbaka dem uttryckligen i stället för att lita på att en annan
    migration kört först.

## 7. Fällor i datan (de dyraste)

Fullständig lista i `docs/api-field-inventory.md` §9.

- **WGS84 är lon-först** i `TrainStation` och vägens `Situation` — men
  **lat-först** i `OperativeEvent`. Återanvänd inte `parse_point()` blint.
- **Västtrafiks koordinater är SWEREF99TM i meter**, inte grader.
- **Publiceringsfönster ≠ störningens längd.** SL:s `publish` har median 53
  dygn, Trafiklabs `active_period` 45. Visa dem aldrig som "pågår till".
- **SL:s `/departures` svarar med nakna tidsstämplar** medan deviations
  svarar med tidszon. Lokalisera till Europe/Stockholm före jämförelse.
- **Trafikverkets `PublicationTime` är inte starttiden.** Använd
  `Deviation.StartTime` (medianfel annars: 862 timmar).
- **`TrackAtLocation = "x"`** betyder att stationen saknar spårnumrering.
- **En tom källa och en död källa ser likadana ut** i `source_events`.
  Därför finns `SourceStatus` — kolla den innan du felsöker "inga tips".
- **Swedavias `DEL` betyder "Borttagen", inte "Delayed".** Statusenum:t
  saknar förseningsstatus helt; `DEL`/`CAN` bär noll resenärer och räknas
  bort. Försening = `(actualUtc ?? estimatedUtc) − scheduledUtc`.
- **Swedavias `{date}` i sökvägen är lokalt datum, inte UTC.** Ett fönster
  som korsar midnatt kräver två hämtningar (idag + imorgon).

## 8. Var arbetet står

**Klart:** pipelinen (sju källor, nationellt), förar-API:t, appen läser från
Django, feedback (🚕/👍/👎), källhälsa, täckningsvy, nästa avgång +
ersättningstrafik, ersättningsregler för 16 län, API-inventering,
**kundlivscykeln** (`fleet/` -- bilar, billicenser, län som rättighet,
parkoppling med engångskod, skiftbyte, prov, prismotor, beställningar,
uppsägning, Stripe-synk, risk och revision; se
`docs/fleet-abonnemang.md`), **kundportalen** (`taxitips-web/portal.html`),
**push-pipelinen** (`core/notify.py` — fyra grindar, skäl vid varje nej),
**favoriter** och **notishistorik** (`OpportunityFavorite`, `PushDelivery`),
länsval i notisinställningarna. Inför lansering, lokalt och inte driftsatt:
hälsa och lås, utkorg, län och kommuner, flödescache, AIS-pilot,
kombinationslager, "i tjänst" och kalibreringsrapport -- läget och
blockerarna står i `docs/lansering-p0.md`.

**Näst på tur** — ur `docs/api-field-inventory.md`, som har mätningen bakom
varje punkt:

| # | Vad | Varför |
|---|---|---|
| 5 | Läs hållplats + klockslag ur SL:s fritext | 21 av 25 agerbara larm; ger koordinater åt Stockholmstips som idag är platslösa |
| 18 | Ta reda på vad `Deviation.Suspended` betyder | `true` på 65% av väghändelserna; om det betyder "vilande" visar vi hundratals pausade vägarbeten som pågående |
| 10 | Trafiklabs `route_id` bär SCB-länskoden | ersätter ortnamnsregex med strukturerad data |
| 11, 12 | Västtrafik: riktning och reservgeokodning | `affectedLines[].directions` finns på 92%, dagens fält på 7% |
| 15, 16 | SMHI: sikt som signal, och väder vid rätt tidpunkt | dimma fångas inte av dagens trösklar |
| 17 | `OperativeEvent` för orsakstext | enda riktiga *varför*-texten i hela flödet |

**P0 — verifierat läge 2026-09-09.** `TAXITIPS_STATUS.md` §7 är skriven mot
den gamla Supabase/Node-arkitekturen (`alerts`-tabellen, `get_smart_alerts`,
edge functions) och beskriver inte längre var koden bor. Det faktiska läget,
kollat mot koden:

| Punkt | Läge |
|---|---|
| Entitlement-grind | **Klar.** Varje endpoint i `core/api.py` går via `entitlement_for_request`. Två vägar, se invariant 6. |
| Stripe-webhook | **Verifierat 2026-09-09 mot Stripe API (livemode):** exakt en webhook-endpoint är registrerad (`we_1U7aT0P67HXLcerWl52HJ5K0`, "TaxiTips Supabase webhook") och den pekar på `https://api.taxitips.se/functions/v1/stripe-webhook` — edge-funktionen i `taxitips-api/supabase/functions/stripe-webhook/`, inte Django. `billing/webhooks.py` är alltså fortsatt korrekt märkt "LOCAL, TEST-MODE ONLY"; Django-backenden finns inte ens som app i Coolify. **Rör inget här utan ett separat, uttryckligen godkänt migreringssteg** (byt webhook-URL i Stripe-dashboarden, verifiera med en riktig cykel, ta sedan bort edge-funktionen) — detta är produktionsnära och finansiellt närliggande per CLAUDE.md. |
| Push-pipeline | **Byggd.** Firebase-projektet är `taxitips-se` (visningsnamn Taxitips; `taxitips` var upptaget globalt). `FIREBASE_SERVICE_ACCOUNT_JSON` finns i lokal `.env` och på `taxitips-celery-worker` + `taxitips-backend` i Coolify (prod + preview). App-paket: `se.taxitips.app`. `push_cycle --simulate` kör beslutskedjan och skriver `push_delivery` utan att skicka. |
| Backuper | **Saknas helt.** Inget `pg_dump` någonstans i repot. Detta är den allvarligaste kvarvarande punkten: CLAUDE.md gör backup-före-migrering till det som *ersätter* mänsklig granskning. |
| Service-role-nyckeln | `SUPABASE_SERVICE_ROLE_KEY` används bara av `seed_local_demo` (lokal utveckling). Django-backenden skriver via sin egen DB-anslutning. Den gamla Node-workern i `taxitips-api/` är inte längre den som kör pipelinen. |

**Kända luckor som inte går att koda bort:** Halland, Sörmland, Jämtland,
Västerbotten och Norrbotten saknas i Trafiklabs ServiceAlerts (404, inte
tomt svar). Västtrafik täcks av en egen adapter eftersom `vt` också 404:ar.
Järnväg och väg täcker däremot hela landet.

## 9. Arbetssätt som fungerat här

- **Mät innan du tror.** Nästan varje bugg i den här kodbasen såg ut som
  saknad data och var felläst data. Hämta ett stickprov och räkna.
- **Ett tomt fält är ett svar.** Skriv "inte verifierat" hellre än en siffra
  du inte kan belägga.
- **Skriv skälet, inte regeln.** Kommentarerna här förklarar varför en
  gräns ser ut som den gör, för att nästa läsare inte ska "förenkla" bort
  den. Fortsätt så.
- **Testa det som går sönder tyst.** Feedbacken var trasig i månader för att
  felet fångades av ett `catch` och tabellen stod på noll rader.
