# On-prem HR-bron: koppelvlak en stappenplan (hybride pilot, ontwerp 4.12)

De AWS-kant van de hybride pilot staat klaar: het portaal heeft een
geauthenticeerde, idempotente **import-API**. De on-prem HR-bron (FastAPI +
PostgreSQL, Docker of VM) bouw je zelf; dit document beschrijft precies hoe die
zich op de AWS-kant aansluit, welke afspraken gelden en hoe je de koppeling en
isolatie test (T-14 / H-01 t/m H-05).

## Uitgangspunten

- On-prem heeft **geen** directe toegang tot de Aurora HR-database. De enige
  toegang is HTTPS (poort 8081) naar de interne ALB van het portaal, via de
  Transit Gateway (VPN of particuliere verbinding).
- De import-API is idempotent op `batch_id` én op e-mailadres (case-insensitive).
- Elke geïmporteerde medewerker krijgt een `employees`-rij, een
  `provisioning_jobs`-rij en een auditrecord; dezelfde Step Functions-workflow
  als bij een handmatige aanvraag start de onboarding.
- De werkplek en de on-prem host kunnen niet bij de HR-database: de
  Security Group van de HR-database staat alleen verkeer toe vanaf de
  portaal-subnetten en de beheer-runner.

## 1. Import-API

### Authenticatie

De import-API gebruikt een gedeeld token (geen Cognito-sessie). Het token staat
in Secrets Manager onder de naam `cs2-dev/portal-import-token` (veld `token`) en
wordt als `IMPORT_API_TOKEN` in de portaalcontainer gezet. De on-prem kant
stuurt het mee in de header `X-Import-Token`.

Token ophalen (vanaf een machine met AWS-rechten):

```bash
aws secretsmanager get-secret-value \
  --region eu-central-1 \
  --secret-id cs2-dev/portal-import-token \
  --query SecretString --output text | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])'
```

Zonder geldig token geeft de API `401`; als het token in de omgeving ontbreekt
geeft de API `503`.

### Endpoints

| Methode | Pad | Doel |
|---|---|---|
| `POST` | `/api/v1/import/employees` | Batch medewerkers importeren (max. 200 per batch) |
| `GET` | `/api/v1/import/batches/{batch_id}` | Status en resultaat van een batch opvragen |

Beide endpoints verwachten de header `X-Import-Token` en werken met JSON.

### POST `/api/v1/import/employees`

```json
{
  "batch_id": "hr-export-2026-12-15-001",
  "source": "onprem-hr",
  "employees": [
    {
      "voornaam": "Nora",
      "achternaam": "de Boer",
      "email": "nora.deboer@innovatech.example",
      "afdeling": "Finance",
      "rol": "hr-medewerker",
      "startdatum": "2027-01-04"
    }
  ]
}
```

- `batch_id` (verplicht, max. 120 tekens): idempotentiesleutel voor de hele batch.
- `source` (optioneel): bronlabel, standaard `onprem`.
- `employees`: niet-lege lijst, maximaal 200 items. Verplichte velden per item:
  `voornaam`, `achternaam`, `email`, `afdeling`, `rol`. `startdatum` is
  optioneel (ISO-datum). Geldige rollen: `developer`, `hr-medewerker`,
  `it-beheerder`, `auditor`.

Antwoorden:

- **202** — batch verwerkt. Nieuwe medewerkers zijn aangemaakt als `PENDING`,
  met een outbox-job die de workflow start. Bestaande e-mailadressen worden
  overgeslagen en in `overgeslagen` gemeld. De response bevat `job_ids` en een
  `resultaat`-object met aantallen en per-medewerker resultaten.
- **200** — dezelfde `batch_id` is al eerder verwerkt (`"idempotent": true`);
  er worden geen dubbele medewerkers of jobs aangemaakt.
- **400** — ongeldige of ontbrekende velden.
- **401** — ongeldig of ontbrekend `X-Import-Token`.
- **503** — import-API niet geconfigureerd.

Voorbeeld met `curl` (via een tunnel of vanaf de on-prem host):

```bash
curl -sS -X POST "http://<alb-host>:8081/api/v1/import/employees" \
  -H "Content-Type: application/json" \
  -H "X-Import-Token: $IMPORT_TOKEN" \
  -d @batch.json
```

Een compleet voorbeeldscript zonder externe afhankelijkheden staat in
`scripts/onprem_import_example.py`.

### GET `/api/v1/import/batches/{batch_id}`

Geeft `batch_id`, `source`, `actor`, aantallen, tijdstip en het volledige
resultaat terug. Gebruik dit om na een storing of timeout de status op te halen.

## 2. Netwerk openzetten (AWS-kant)

De AWS-kant is standaard dicht. Twee zaken zet je aan zodra je on-prem bron
bestaat:

1. **Toegang tot de import-API** — zet het CIDR-blok van je on-prem netwerk in
   `cs2-platform/infra/terraform.tfvars`:

   ```hcl
   cs3_onprem_import_allowed_cidrs = ["10.30.0.0/16"]
   ```

   Terraform voegt dan een ingress-regel toe op de ALB-Security-Group voor
   poort 8081 vanaf dat CIDR. Zonder deze variabele blijft de ALB alleen
   bereikbaar vanaf de Platform-VPC.

2. **Route naar de ALB** — koppel de on-prem omgeving via AWS Site-to-Site VPN
   (of Direct Connect / WireGuard-fallback) aan de bestaande Transit Gateway.
   Belangrijk: de TGW-route tabellen hebben nu alleen routes tussen de Platform-
   en Workload-VPC. Voeg aan de TGW-route tabel van de Platform-VPC een route
   naar het on-prem CIDR toe die naar de VPN-attachment wijst (en andersom de
   on-prem route naar `10.10.0.0/16` via de VPN). De ALB staat in de Platform-
   VPC (DMZ-subnetten); de HR-database staat in de Workload-VPC en hoeft geen
   route voor on-prem te hebben.

   Let op: de HR-database-Security-Group staat **geen** on-prem CIDR toe. Ook
   als er per ongeluk een TGW-route naar de Workload-VPC zou bestaan, blijft
   poort 5432 vanaf on-prem geblokkeerd.

Zonder VPN kun je de import-API eerst testen via een SSM-port-forward naar de
ALB (dezelfde methode als in `webapp_portal/README.md`):

```bash
cd cs2-platform
ALB_HOST="$(terraform -chdir=infra output -raw portal_url | sed 's#http://##; s#:8081##')"
RUNNER="$(terraform -chdir=infra output -raw runner_instance_id)"
aws ssm start-session --target "$RUNNER" \
  --document-name AWS-StartPortForwardingSessionToRemoteHost \
  --parameters "{\"host\":[\"$ALB_HOST\"],\"portNumber\":[\"8081\"],\"localPortNumber\":[\"8081\"]}"
```

## 3. Wat de on-prem HR-bron zelf moet doen (bouwblok)

De on-prem component is bewust niet in deze repository gebouwd; hieronder staat
het contract dat jouw implementatie nodig heeft:

1. **Opslag**: PostgreSQL-database met de HR-bron (fictieve medewerkers).
2. **API**: bijvoorbeeld FastAPI met een endpoint dat nieuwe of gewijzigde
   medewerkers als batch exporteert naar `POST /api/v1/import/employees`.
3. **Batch-ID**: genereer per export een stabiele `batch_id` (bijv.
   `hr-export-<datum>-<volgnummer>`). Herhaal je dezelfde batch na een
   timeout, dan blijft de import idempotent.
4. **Retries**: bij netwerkfouten (VPN down) exponentiële backoff met een
   maximum; na de limiet markeer je de batch lokaal als `FAILED` en alarmeer je.
   De portal-job blijft zichtbaar in het portaal; IT kan een mislukte
   onboarding opnieuw starten.
5. **Token**: lees het token uit een lokale secret-store of environment
   variable; zet het nooit in Git.
6. **Geen directe database-toegang**: de on-prem service heeft alleen HTTPS
   poort 443/8081 naar de ALB nodig. Poort 5432 naar de HR-database is niet
   nodig en wordt geblokkeerd.

## 4. Testen (T-14 en H-01 t/m H-05)

| Test | Scenario | Verwacht bewijs |
|---|---|---|
| H-01 / T-14 | Eén medewerker importeren via de import-API | `202`, `employees`-rij, `provisioning_jobs`-rij, auditregel `onboarding_aangevraagd` met `bron=import`, workflow start |
| H-02 | Dezelfde `batch_id` opnieuw sturen | `200` met `idempotent: true`, geen dubbele medewerker of job |
| H-02b | Nieuwe batch met bestaand e-mailadres | Medewerker in `overgeslagen`, geen dubbele rij |
| H-03 | VPN down tijdens import | On-prem retry/FAILED + alert; portal toont geen half aangemaakte medewerker |
| H-04 | Vanaf on-prem `psql`/HTTP naar HR-database | Verbinding geblokkeerd (Security Group deny); alleen import-API op 8081 bereikbaar |
| H-05 | Audit controleren | Import en daaropvolgende workflowstappen staan in `audit_events` en de S3-auditbucket met actor, tijd, resultaat en correlatie-ID |

## 5. Opruimen / bewust niet gedaan

- Er is geen VPN- of TGW-attachment automatisch aangemaakt: dat vereist jouw
  on-prem gateway-IP en CIDR. De variabele `cs3_onprem_import_allowed_cidrs`
  staat klaar; de rest van de netwerkkoppeling maak je samen met je on-prem
  implementatie.
- De on-prem host, database en FastAPI-service vallen buiten deze repo; dit
  document en `scripts/onprem_import_example.py` zijn het contract.
