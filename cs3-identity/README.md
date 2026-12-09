# CS3 identity lifecycle — implementatie

Deze map bevat de werkende identity-kant van de CS3-oplossing. De code volgt
het ontwerp in `03 - Ontwerp/Ontwerp CS3 - detail.docx` en is lokaal te draaien
en te testen zonder AWS-account.

```
medewerkers.db  ──►  lifecycle.py  ──►  IAM Identity Center
       ▲                  │
       │                  ├──►  Cognito (sessies + groepen)
       └── status ◄───────┴──►  audit.log (JSONL, geen PII)
```

## Wat is geïmplementeerd?

| Ontwerp | Onderdeel | In deze code |
|---|---|---|
| 4.2.1 | Rollen: Developer, HR/Finance, IT-beheerder, Auditor | `rollen.json` |
| 4.3 | Identity Center als bron, Cognito als OIDC-facade | `AwsIdentityCenter`, `AwsCognito` |
| 4.3 | RBAC per groep, least privilege | groepssynchronisatie in `LifecycleService` |
| 4.4 | Statusflow `PENDING → PROVISIONING → ACTIVE`, fout naar `FAILED` | `Status`, `Repository.transition` |
| 4.4 | Idempotent op e-mail/gebruiker/correlatie-ID | `join`, `move`, `leave` |
| 4.4 | Retries met backoff, daarna definitief falen | `met_retry`, `TransientError` |
| 4.4 | Audit met actor, actie, entiteit, tijd, resultaat en correlatie-ID | `AuditLog` |
| 4.11 | Echte maatregel: groepen weg, Cognito-sessies intrekken, Cognito uitschakelen | `LifecycleService.leave` |
| 4.11 | Identity Center-disable is console-only | `ManualStepRequired` + aparte auditregel |
| 4.11 | Optioneel hard verwijderen | `leave --hard` |
| 4.7 | Relationele opslag | SQLite in de demo; dezelfde velden als Aurora |

## Snel starten

Vereist alleen Python 3.10 of nieuwer. `boto3` is alleen nodig voor de
AWS-providers.

```bash
cd cs3-identity

python3 lifecycle.py init-db          # demodata
python3 lifecycle.py rollen           # rollenmatrix
python3 lifecycle.py setup            # groepen aanmaken
python3 lifecycle.py join 1004        # account + groepen + Cognito
python3 lifecycle.py show 1004
python3 lifecycle.py move 1004 --role it-beheerder
python3 lifecycle.py leave 1004       # echte maatregel
python3 lifecycle.py show 1004
python3 lifecycle.py audit -n 12
```

De demo-state komt in `data/` (database, identity.json, cognito.json,
audit.log). Verwijder die map voor een schone demo.

## De echte maatregel (ontwerp 4.11)

`leave` doet bewust in deze volgorde:

1. **Identity Center-groepen intrekken** — de gebruiker verliest alle
   rolgebonden toegang.
2. **Cognito-sessies intrekken** — `AdminUserGlobalSignOut`, zodat bestaande
   tokens niet doorwerken.
3. **Cognito-account uitschakelen** — `AdminDisableUser`.
4. **Cognito-groepen verwijderen** — ook de portaalrol gaat weg.
5. **Identity Center uitschakelen** — dit kan alleen in de console. De code
   probeert het, vangt `ManualStepRequired` af en schrijft een expliciete
   auditregel `handmatige_consolestap`.
6. **Optioneel hard verwijderen** met `--hard`.

Elke stap is idempotent: `leave` twee keer uitvoeren geeft geen fout en geen
dubbele acties.

## Statusmodel

```
PENDING ──► PROVISIONING ──► ACTIVE
                 │
                 └──────────► FAILED
ACTIVE / PENDING / FAILED ──► OFFBOARDING ──► OFFBOARDED
```

- Een mislukte join laat de medewerker op `FAILED` staan met de fout in de
  database; opnieuw `join` is veilig.
- Een mislukte leave blijft op `FAILED`; opnieuw `leave` pakt de rest op.
- Statusovergangen zijn conditioneel (`WHERE status IN (...)`), zodat twee
  processen elkaar niet overschrijven.

## Audit

`audit.log` is JSON Lines. Elke regel bevat:

```json
{"tijd":"...","correlatie_id":"...","uitvoerder":"...","actie":"join_klaar",
 "medewerker_id":1004,"resultaat":"ok"}
```

Bewust **geen** naam, e-mailadres of andere PII. De auditor kan op
`medewerker_id` en `correlatie_id` filteren; het ontwerp schrijft dezelfde
velden voor in Aurora/S3.

## AWS: zo werkt het in je account

De map `infra/` bevat een zelfstandige Terraform-stack. Die maakt:

- een **Cognito user pool** met hosted UI, OIDC-client en de vier portaal-groepen;
- de **Identity Center-groepen** `ino-alle-medewerkers`, `ino-developers`,
  `ino-hr`, `ino-platform-admins` en `ino-auditors`;
- een **IAM-rol en -policy** met least-privilege rechten voor de lifecycle;
- **SSM-parameters** met de pool-ID, client-ID, het Identity Store-ID en de
  audit-bucket;
- een **S3-bucket** voor het audit-log (versiebeheer en SSE; Object Lock optioneel).

### Stap 0 — credentials en boto3

```bash
aws configure sso          # of: aws configure
aws sts get-caller-identity
python3 -m pip install -r requirements.txt
```

### Stap 1 — Identity Center aanzetten

Dit kan **niet** met Terraform: AWS heeft geen API om Identity Center voor het
eerst aan te zetten. Doe dit eenmalig in de console:

1. IAM Identity Center > **Enable**.
2. Kies een **organization instance**, niet de account instance.
3. Onthoud de regio; die moet gelijk zijn aan `aws_region`.

> Het Fontys-account blokkeert `sso:*` met een SCP. Gebruik een eigen AWS-account
> of een account waar Identity Center al werkt. Zet in dat geval
> `enable_identity_center = false` in `terraform.tfvars`; dan maakt Terraform
> alleen Cognito en de IAM/SSM/S3-resources. De AWS-identityflow kan dan niet
> draaien; gebruik voor de demo de lokale provider.

### Stap 2 — Terraform toepassen

```bash
cd infra
cp terraform.tfvars.example terraform.tfvars
# vul eventueel de echte callback-URL van de ALB/het portaal in
terraform init
terraform plan
terraform apply
```

Of in één keer vanuit de map `identity-lifecycle`:

```bash
./scripts/deploy.sh
```

De state staat standaard lokaal. Voor een team zet je een S3-backend in
`versions.tf` (bucket, key, regio, `use_lockfile = true`), net als in
`cs2-platform/infra/backend.tf`.

### Stap 3 — omgeving laden en controleren

```bash
cd ..
eval "$(./scripts/aws-env.sh)"
python3 scripts/preflight.py
```

`preflight.py` controleert read-only: je AWS-identiteit, de Identity
Center-instance, de Cognito-pool en de audit-bucket. Het script stopt meteen
als er iets ontbreekt.

### Stap 4 — de lifecycle draaien

```bash
python3 lifecycle.py --provider aws --cognito aws --audit s3 doctor
python3 lifecycle.py --provider aws --cognito aws --audit s3 setup
python3 lifecycle.py --provider aws --cognito aws --audit s3 join 1004
python3 lifecycle.py --provider aws --cognito aws --audit s3 show 1004
python3 lifecycle.py --provider aws --cognito aws --audit s3 leave 1004
```

`doctor` doet alleen read-only controles. `setup` maakt de groepen aan.
`join` en `leave` werken daarna tegen Identity Center en Cognito.

Is Identity Center niet beschikbaar (of blokkeert een SCP `sso:*`), gebruik dan
de Cognito-only fallback:

```bash
python3 lifecycle.py --provider cognito --cognito aws --audit s3 doctor
python3 lifecycle.py --provider cognito --cognito aws --audit s3 setup
python3 lifecycle.py --provider cognito --cognito aws --audit s3 join 1004
```


De **database** is in deze demo nog SQLite (`data/medewerkers.db`). Op een
EC2-runner zet je `--data` op een pad op een EBS-volume dat blijft staan; de
Aurora-variant is de volgende stap.

### Stap 5 — audit controleren

```bash
aws s3 ls "s3://$CS3_AUDIT_BUCKET/audit/" --recursive | tail
python3 lifecycle.py --provider aws --cognito aws --audit s3 audit -n 10
```

Zonder `--audit s3` schrijft het script lokaal naar `data/audit.log`.

### Wat Terraform niet doet

- **SAML-federatie** tussen Identity Center en Cognito: de pool, client en
  groepen worden aangemaakt, maar de SAML-app en attribuut-mapping stel je in
  de Identity Center-console in. De lifecycle-code heeft die federatie niet
  nodig; die werkt via de Identity Store- en Cognito-API's.
- **ALB/portaal**: de callback-URL staat standaard op localhost. Vul de echte
  URL in zodra de ALB bestaat.
- **Permission sets** voor `ReadOnlyAccess` en `PlatformAdmin`: die koppel je
  in de console aan de groepen (zoals in het ontwerp).
- **Aurora/S3 Object Lock**: de S3-bucket heeft versiebeheer en SSE. Zet
  `enable_object_lock = true` voor een onveranderlijk audit-log in productie.

### Problemen oplossen

| Melding | Oorzaak / oplossing |
|---|---|
| `ExpiredToken` | `aws sso login` opnieuw uitvoeren. |
| `AccessDenied` bij `sso:ListInstances` | SCP van de organisatie; gebruik een ander account. |
| `Geen IAM Identity Center-instance` | Identity Center aanzetten of `enable_identity_center = false`. |
| `ILM_COGNITO_POOL_ID ontbreekt` | `eval "$(./scripts/aws-env.sh)"` vergeten. |
| Cognito-gebruiker niet gevonden | De federatieve gebruiker ontstaat pas bij de eerste login; dat is normaal. |
| Domeinnaam al in gebruik | `cognito_domain_prefix` in `terraform.tfvars` aanpassen. |
| Identity Center-groep bestaat al | Zet `manage_identity_store_groups = false` of importeer de groep. |

### Opruimen

```bash
cd infra
terraform destroy
```

De audit-bucket heeft `force_destroy = true` in de demo. Voor productie zet je
dat uit en gebruik je Object Lock.

> De Terraform is met `terraform validate` gecontroleerd. De AWS-providers zijn
> in deze omgeving niet tegen een live account getest; de lokale providers en
> alle 18 tests draaien wel zonder cloud.

## GitHub Actions

Een push naar `main` met wijzigingen in `cs3-identity/**` start automatisch
`.github/workflows/cs3-identity.yml`:

1. de 18 Python-tests;
2. `terraform fmt`, `init -backend=false` en `validate`;
3. `terraform apply` met de GitHub OIDC-rol;
4. preflight en `doctor` als Identity Center beschikbaar is.

De workflow zet `enable_identity_center` automatisch op `true` als
`aws sso-admin list-instances` een instance vindt; anders op `false` en dan
worden alleen Cognito, IAM, SSM en S3 aangemaakt. In dat laatste geval gebruikt
de smoke test de **Cognito-only fallback** (`--provider cognito`), zodat de
join/leave-flow alsnog in AWS werkt. De state staat in
`cs3/dev/identity/terraform.tfstate` in de bestaande CS2-state-bucket.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Verwacht: **18 tests, OK**. De tests dekken:

- join maakt account, groepen en Cognito-groep;
- join en leave zijn idempotent;
- move wisselt de groepen;
- leave trekt groepen, sessies en Cognito in;
- harde leave verwijdert beide accounts;
- tijdelijke fouten worden opnieuw geprobeerd;
- blijvende fouten zetten de status op `FAILED`;
- de console-only disable wordt een handmatige auditstap;
- de audit bevat geen PII en heeft één correlatie-ID per operatie;
- de rolnamen en groepen komen overeen met het ontwerp.

## Wat valt buiten deze code?

Deze module doet de identity- en toegangslaag. Het ontwerp vraagt daarnaast om:

- Terraform voor VPC/EKS/Aurora/Step Functions (de identity-infra staat al in `infra/`);
- de Step Functions-definitie en Lambda-wiring;
- het Flask-portaal en de ALB/OIDC-configuratie;
- de werkplekprovisioning (EC2/WorkSpaces, SSM/Ansible);
- de productie-database (Aurora PostgreSQL) in plaats van SQLite.

De service is zo opgezet dat dezelfde stappen in Step Functions-taken te
plaatsen zijn: `join` = valideren → account → groepen → Cognito → audit,
`leave` = groepen → sessies → Cognito → Identity Center → audit.
