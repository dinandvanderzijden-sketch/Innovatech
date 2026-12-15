# CS3 self-service portaal

Flask-portaal volgens ontwerp **4.5** (self-service portaal) en de endpoints uit
**tabel 11**. Het draait als container op ECS Fargate achter de interne ALB;
de app doet de OIDC-login via de Cognito-pool uit de CS3 identity-stack en
schrijft aanvragen + outbox-jobs naar de Aurora **HR-database** (ontwerp 4.7).

> **Let op:** het ontwerp noemt EKS als containerplatform. De werkende demo
> draait op de bestaande ECS/ALB-stack van CS2, zodat het portaal snel en
> betaalbaar bereikbaar is. De applicatie is container-native en kan later
> zonder codewijziging naar EKS.

## Wat het doet

- **Dashboard** met statusaantallen, recente wijzigingen, workflow-jobs en auditregels.
- **Medewerkers** zoeken en filteren op status, rol en naam.
- **Onboarding aanvragen** (HR): medewerker op `PENDING`, outbox-job + EventBridge-event.
- **Offboarding aanvragen** (HR): status `OFFBOARDING`, outbox-job + EventBridge-event.
- **Retry** (IT) voor een `FAILED`-aanvraag: nieuwe job met hetzelfde soort werk.
- **Rollenmatrix** (HR/IT) en de `roles`/`applications`/`role_applications`-tabellen.
- **Provisioning-jobs**: de detailpagina toont status, huidige stap, pogingen en laatste fout.
- **API** onder `/api/v1/...` volgens de ontwerptabel, plus de on-prem **import-API**
  (`/api/v1/import/...`, zie `docs/ONPREM-IMPORT.md`).
- **Workflow-koppeling**: het portaal schrijft een job in de transactionele outbox
  (`provisioning_jobs.event_sent = false`) en publiceert daarna een
  `LifecycleRequested`-event op de EventBridge-bus. De EventBridge-regel start de
  Step Functions-workflow; een scheduled Lambda publiceert openstaande outbox-jobs
  als fallback. De workflow-Lambda werkt dezelfde HR-database en audit bij.
- **Health**: `/healthz` (geen database), `/readyz` (database-ping),
  `/metrics` (Prometheus-tekst, inclusief jobstatussen).
- **Audit** bij elke mutatie: actor, actie, resultaat, correlatie-ID; daarnaast
  een best-effort S3-spiegeling in de auditbucket.
- **RBAC** op basis van Cognito-groepen: `portal-hr`, `portal-beheerder`,
  `portal-auditor`, `portal-developer`.
- **CSRF**, secure headers, inputvalidatie en foutmeldingen zonder interne details.

## Databaseschema

De tabellen volgen ontwerp 4.7: `employees`, `roles`, `applications`,
`role_applications`, `provisioning_jobs`, `audit_events`. Voor de hybride
import is `import_batches` toegevoegd. SQLAlchemy maakt de tabellen aan bij
startup en seedt de rollen/applicaties uit de rollenmatrix.

## Lokaal draaien

```bash
cd cs2-platform/webapp_portal
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

DEV_AUTH=true DEV_ROLE=hr DEV_USER=hr@innovatech.example \
  DATABASE_URL=sqlite:///./portal.db \
  flask --app 'app:create_app()' run --port 8000
```

Open <http://localhost:8000>. Met `DEV_ROLE=it` of `auditor` zie je de andere
rechten. Zonder `DEV_AUTH` stuurt de app je naar de Cognito-login; de ALB-headers
worden alleen nog als fallback gebruikt.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

De tests gebruiken SQLite en een testclient; er is geen AWS of PostgreSQL nodig.

## Productie-configuratie (ECS-taskdefinitie in `infra/portal.tf`)

| Variabele | Betekenis |
|---|---|
| `DB_HOST`, `DB_PORT`, `DB_NAME` | Aurora HR-database (`hr`) |
| `DB_USER`, `DB_PASSWORD` | uit Secrets Manager (`cs2-dev/hr-db`) |
| `SECRET_KEY` | Flask-sessies en CSRF |
| `COGNITO_DOMAIN`, `COGNITO_CLIENT_ID`, `COGNITO_CLIENT_SECRET` | Cognito OIDC |
| `COGNITO_REDIRECT_URI` | `http://localhost:8081/oauth2/idpresponse` (SSM-tunnel) |
| `EVENT_BUS_NAME` | EventBridge-bus `cs2-dev-cs3-lifecycle` |
| `AUDIT_BUCKET` | auditbucket uit de identity-stack |
| `IMPORT_API_TOKEN` | gedeeld token voor de on-prem import-API (uit Secrets Manager) |
| `DEV_AUTH` | `false` in AWS; `true` alleen lokaal |
| `SEED_DEMO` | `true` vult een lege database met drie demo-medewerkers |
| `CSRF_ENABLED` | `true` in productie |

In AWS zet Terraform (`infra/portal.tf`) deze waarden en de secrets klaar. De
ALB luistert op poort **8081**; de Cognito-client heeft
`http://localhost:8081/oauth2/idpresponse` als callback.

## Cognito-gebruiker

Terraform maakt geen gebruiker aan. Maak er één en koppel de rol:

```bash
POOL_ID="$(aws cognito-idp list-user-pools --max-results 20 \
  --query "UserPools[?Name=='cs3-dev-portal'].Id | [0]" --output text)"

aws cognito-idp admin-create-user \
  --user-pool-id "$POOL_ID" \
  --username demo@innovatech.example \
  --user-attributes Name=email,Value=demo@innovatech.example Name=email_verified,Value=true \
  --message-action SUPPRESS \
  --temporary-password 'KiesEenSterkWachtwoord1!'

aws cognito-idp admin-add-user-to-group \
  --user-pool-id "$POOL_ID" \
  --username demo@innovatech.example \
  --group-name portal-beheerder
```

## Bereikbaarheid

De ALB is intern. Gebruik vanaf je laptop een SSM-port-forward naar de ALB:

```bash
ALB_HOST="$(terraform -chdir=infra output -raw portal_url \
  | sed 's#http://##; s#:8081##')"
RUNNER="$(terraform -chdir=infra output -raw runner_instance_id)"

aws ssm start-session --target "$RUNNER" \
  --document-name AWS-StartPortForwardingSessionToRemoteHost \
  --parameters "{\"host\":[\"$ALB_HOST\"],\"portNumber\":[\"8081\"],\"localPortNumber\":[\"8081\"]}"
```

Open daarna <http://localhost:8081>. De callback-URL is
`http://localhost:8081/oauth2/idpresponse`.

## On-prem import-API

De hybride koppeling is voorbereid: `POST /api/v1/import/employees` met
`X-Import-Token` is idempotent op `batch_id` en e-mailadres. Zie
`../docs/ONPREM-IMPORT.md` voor het contract, het netwerk en de teststappen.
