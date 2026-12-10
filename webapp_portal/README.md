# CS3 self-service portaal

Flask-portaal volgens ontwerp **4.5** (self-service portaal) en de endpoints uit
**tabel 11**. Het draait als container op ECS Fargate achter de interne ALB;
de ALB doet de OIDC-login via de Cognito-pool uit de CS3 identity-stack.

> **Let op:** het ontwerp noemt EKS als containerplatform. Deze eerste versie
> draait op de bestaande ECS/ALB-stack van CS2, zodat het portaal snel en
> betaalbaar werkt. De applicatie is container-native en kan later zonder
> codewijziging naar EKS.

## Wat het doet

- **Dashboard** met statusaantallen en recente auditregels.
- **Medewerkers** zoeken en filteren op status, rol en naam.
- **Onboarding aanvragen** (HR): medewerker op `PENDING`, auditrecord.
- **Offboarding aanvragen** (HR): status `OFFBOARDING`, auditrecord.
- **Retry** (IT) voor een `FAILED`-aanvraag.
- **Rollenmatrix** (HR/IT).
- **API** onder `/api/v1/...` volgens de ontwerptabel.
- **Health**: `/healthz` (geen database), `/readyz` (database-ping),
  `/metrics` (Prometheus-tekst).
- **Audit** bij elke mutatie: actor, actie, resultaat, correlatie-ID.
- **RBAC** op basis van Cognito-groepen: `portal-hr`, `portal-beheerder`,
  `portal-auditor`, `portal-developer`.
- **CSRF**, secure headers, inputvalidatie en foutmeldingen zonder interne
  details.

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
rechten. Zonder `DEV_AUTH` verwacht de app de ALB-headers
`x-amzn-oidc-accesstoken`; los daarvan geeft hij 401.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

De tests gebruiken SQLite en een testclient; er is geen AWS of PostgreSQL nodig.

## Productie-configuratie

| Variabele | Betekenis |
|---|---|
| `DB_HOST`, `DB_PORT`, `DB_NAME` | Aurora-webdatabase |
| `DB_USER`, `DB_PASSWORD` | uit Secrets Manager |
| `SECRET_KEY` | Flask-sessies en CSRF |
| `DEV_AUTH` | `false` in AWS; `true` alleen lokaal |
| `SEED_DEMO` | `true` vult een lege database met drie demo-medewerkers |
| `CSRF_ENABLED` | `true` in productie |

In AWS zet Terraform (`infra/portal.tf`) deze waarden en de secrets klaar. De
ALB luistert op poort **8081**; de Cognito-client heeft
`http://localhost:8081/oauth2/idpresponse` als callback.

## Toegang

De ALB doet de login via Cognito. Er wordt geen gebruiker automatisch
aangemaakt. Maak er één in de Cognito-console of via de CLI en voeg die toe aan
`portal-beheerder` (of `portal-hr`, `portal-auditor`):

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

Zet Identity Center aan en federationeer het met Cognito als je de echte
Identity Center-gebruikers wilt gebruiken; dan is handmatige gebruikersaanmaak
niet nodig.

## Bereikbaarheid

De ALB is intern. Gebruik vanaf je laptop een SSM-port-forward naar de ALB of
draai de browser op een beheerde runner in de VPC. De callback-URL is
`http://localhost:8081/oauth2/idpresponse`, zodat de Cognito-login via de
tunnel werkt.

De URL vind je met:

```bash
cd ..
terraform -chdir=infra output -raw portal_url
```

Omdat de ALB intern is, open je hem via een SSM-port-forward. Bijvoorbeeld met
de bestaande runner:

```bash
ALB_HOST="$(terraform -chdir=infra output -raw portal_url | sed 's#http://##; s#:8081##')"
RUNNER="$(terraform -chdir=infra output -raw runner_instance_id)"

aws ssm start-session --target "$RUNNER" \
  --document-name AWS-StartPortForwardingSessionToRemoteHost \
  --parameters "{\"host\":[\"$ALB_HOST\"],\"portNumber\":[\"8081\"],\"localPortNumber\":[\"8081\"]}"
```

Open daarna <http://localhost:8081> en log in met de demo-gebruiker.


## Wat nog niet is aangesloten

- De portal schrijft de aanvraag en audit, maar start nog geen Step
  Functions-workflow. De koppeling met de identity-workflow is de volgende
  stap; de losse `cs3-identity`-module doet het echte join/leave al.
- De productieversie gebruikt EKS in plaats van ECS.
- Een aparte Aurora HR-database in plaats van de bestaande web-database.
