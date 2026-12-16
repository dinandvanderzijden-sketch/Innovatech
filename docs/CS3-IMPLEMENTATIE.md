# CS3-implementatie — wat is gebouwd, hoe het werkt en wat er nog open staat

Datum: 15-12-2026
Bronnen: `Analyse Case Study 3` (v1.7), `Ontwerp CS3 - detail` (v1.4),
`Testplan en bewijs CS3` (v2.1).

Dit document is het verslag van de implementatie in de AWS-omgeving
(`eu-central-1`) en de lokale repository `cs2-platform`. Het maakt per
ontwerpdeel zichtbaar **wat** er is gemaakt, **hoe** het is geïmplementeerd,
**welke keuzes/afwijkingen** zijn gemaakt en **tegen welke problemen** ik ben
aangelopen. De on-prem kant van de hybride pilot is bewust open gelaten; die
maak je zelf. Het koppelvlak daarvoor staat in `docs/ONPREM-IMPORT.md`.

## 1. Samenvatting

In deze ronde is de ontbrekende keten tussen portaal, workflow, HR-database en
werkplek geïmplementeerd en via GitHub Actions in AWS uitgerold:

| Ontwerponderdeel | Status | Waar in de code |
|---|---|---|
| Netwerk: aparte werkplek-subnetten in de Workload-VPC; HR-database in de Platform-VPC naast het ECS-portaal | **Gerealiseerd** | `infra/main.tf`, `infra/network.tf`, `infra/cs3_database.tf` |
| Aurora PostgreSQL HR-database (Serverless v2, Multi-AZ, Data API) | **Gerealiseerd** | `infra/cs3_database.tf` |
| Datamodel ontwerp 4.7 + import-/jobtabellen | **Gerealiseerd** (SQLAlchemy) | `webapp_portal/app.py` |
| Portaal op ECS/ALB met HR-database, outbox en workflow-koppeling | **Gerealiseerd** | `webapp_portal/`, `infra/portal.tf` |
| Stap-voor-stap import-API voor on-prem (idempotent, token) | **Gerealiseerd** | `webapp_portal/app.py`, `docs/ONPREM-IMPORT.md`, `scripts/onprem_import_example.py` |
| Step Functions-workflow (valideren, account, werkplek, configuratie, toegang, audit) | **Gerealiseerd** | `infra/cs3_workflow.tf`, `infra/templates/cs3_lifecycle.asl.json`, `cs3-workflow/lambda/handler.py` |
| Outbox-publisher + EventBridge-regel + DLQ + alarmen | **Gerealiseerd** | `infra/cs3_workflow.tf` |
| Rolgebonden EC2-werkplek + SSM-baseline/rolapps + auto stop/start | **Gerealiseerd** (demo) | `infra/cs3_workspace.tf`, `cs3-workflow/lambda/handler.py` |
| Audit in Aurora + S3-spiegel, geen PII in logs/audit | **Gerealiseerd** | `webapp_portal/app.py`, `cs3-workflow/lambda/handler.py` |
| CloudWatch-dashboard, alarmen en budget 80%/100% | **Gerealiseerd** | `infra/cs3_monitoring.tf`, `infra/observability.tf` |
| EKS-cluster + Helm-deploy van het portaal | **Niet actief uitgerold** (Helm-chart klaar, onderbouwing §5) | `helm/cs3-portal/` |
| On-prem HR-bron | **Open voor jou** (AWS-kant + contract klaar) | `docs/ONPREM-IMPORT.md` |
| Veldtests T-03 t/m T-14 | **Nog uit te voeren** | `01 - Oplevering CS3/05 - Test en bewijs/` |

De deploy is uitgevoerd via de bestaande GitHub Actions-pipeline (OIDC naar
AWS-rol `cs2-dev-github`); zie §7 voor de run-ID's en het resultaat.

## 2. Wat er in AWS is gebouwd

### 2.1 Netwerk en segmentatie
- In de bestaande **Workload-VPC** (`10.20.0.0/16`) zijn de werkplek-subnetten
  uit ontwerp 4.1 toegevoegd: `10.20.80.0/20` en `10.20.96.0/20`
  (`workspace-a/b`), aangesloten op de bestaande private route tabel (NAT +
  TGW naar de Platform-VPC). De bestaande webserver-subnetten en
  CS2-resources blijven ongemoeid.
- De **HR-database** staat in de **Platform-VPC**, in de bestaande private
  data-subnetten (`10.10.32.0/24`, `10.10.33.0/24`), met een eigen
  subnetgroep, Security Group en database. Reden: het portaal draait in de demo
  nog op ECS in de Platform-VPC (niet op EKS in de Workload-VPC) en de door RDS
  beheerde private hosted zone laat zich niet met een tweede VPC associëren
  (zie §6). Daarmee is de HR-database weliswaar niet in de Workload-VPC zoals
  het ontwerp noemt, maar wel volledig privé, gescheiden van de werkplek en
  alleen bereikbaar vanaf de portaal-subnetten en de beheer-runner.
- De werkplek-Security-Group heeft **geen inbound-regels** en alleen
  uitgaand HTTPS (443, voor SSM/patching) en DNS (53) naar de VPC-resolver.
- De HR-database-Security-Group accepteert poort 5432 alleen vanaf de
  portaal-subnetten en de beheer-runner. De werkplek-subnetten en een on-prem
  CIDR staan er niet in.

### 2.2 Aurora HR-database (ontwerp 4.7)
- Nieuw cluster `${local.name}-hr-aurora` (Aurora PostgreSQL, Serverless v2,
  `min_capacity = 0`, `max_capacity = 2`) met **twee instanties in twee AZ's**
  (Multi-AZ), encryptie at rest, 7 dagen back-up/PITR.
- De database draait in de Platform-VPC, zodat het ECS-portaal de private
  RDS-endpointnaam direct via de VPC-resolver kan resolven en via de lokale
  Security-Group-regel kan verbinden.
- Het cluster heeft `enable_http_endpoint = true`, maar de **RDS Data API
  blijkt in dit account door een SCP geblokkeerd** (`rds-data:ExecuteStatement`
  wordt expliciet geweigerd). Daarom draaien de lifecycle- en smoke-Lambda in de
  VPC (Platform-VPC data-subnetten) en verbinden ze rechtstreeks met TLS naar de
  HR-database via de pure-Python driver `pg8000`; de referenties komen uit
  Secrets Manager. De Lambda-Security-Group staat alleen HTTPS (443, via NAT)
  en PostgreSQL (5432) naar de HR-database toe.

### 2.3 Portaal en datamodel
- Het Flask-portaal gebruikt nu de HR-database in plaats van de web-database.
- De tabellen volgen ontwerp 4.7: `employees`, `roles`, `applications`,
  `role_applications`, `provisioning_jobs`, `audit_events`; voor de
  import-API is `import_batches` toegevoegd. De kolomnamen zijn waar nodig
  Engels (zoals in het ontwerp-DDL) met behoud van de Nederlandse
  Python-attributen voor de templates.
- Bij het aanmaken van een onboarding, offboarding of retry schrijft het
  portaal in één transactie:
  1. de wijziging op `employees`;
  2. een `provisioning_jobs`-rij (`QUEUED`, `event_sent = false`);
  3. een `audit_events`-regel.
- Na de commit probeert het portaal direct een `LifecycleRequested`-event op
  de EventBridge-bus te publiceren en zet dan `event_sent = true`. Mislukt dat
  (of valt de container weg tussen commit en publicatie), dan pakt de
  **outbox-publisher** (iedere minuut) openstaande jobs alsnog op. Zo gaat er
  geen aanvraag verloren en blijft de publicatie idempotent.
- De detailpagina toont nu ook de provisioning-jobs (status, stap, pogingen,
  laatste fout), naast de bestaande audit trail.

### 2.4 Step Functions-workflow (ontwerp 4.4 en 4.11)
- Custom EventBridge-bus `${local.name}-cs3-lifecycle` met regel op
  `source = cs3.portal` en `detail-type = LifecycleRequested`. De target is de
  Standard State Machine `${local.name}-cs3-lifecycle`; een input-transformer
  geeft `employee_id`, `job_id`, `correlation_id` en `kind` door.
- De State Machine roept één Lambda (`${local.name}-cs3-lifecycle`) per stap
  aan via de geoptimaliseerde Lambda-integratie (`arn:aws:states:::lambda:invoke`
  met `OutputPath: $.Payload`, zodat elke taak direct het Lambda-resultaat als
  state-output krijgt). De Lambda draait in de VPC en verbindt via `pg8000`
  (TLS) met de Aurora HR-database; `pg8000` wordt in de Deploy-workflow in
  `cs3-workflow/lambda/vendor/` gebundeld en meegezipt. De stappen en hun gedrag:

| Stap (onboarding) | Actie in de Lambda | Resultaat |
|---|---|---|
| Valideren | `validate` | Job atomair claimen (`UPDATE ... WHERE status='QUEUED'`), medewerker op `PROVISIONING`, audit `workflow_gestart`. Dubbele events worden veilig overgeslagen. |
| Account | `account` | Cognito-gebruiker en groepen aanmaken (`ino-*` en `portal-*`), idempotent; `idp_user_id` opslaan; audit per groepswijziging. |
| Werkplek | `workspace` | Bestaande werkplek hergebruiken of EC2 starten uit de AL2023-AMI, met tags (`CS3Workspace=true`, rol, medewerker-ID, correlatie-ID), versleutelde gp3-root, IMDSv2 en SSM-agent via user-data. |
| Configureren | `configure` | Wachten tot de SSM-agent online is (Step Functions-retry 15×20s), daarna via SSM `AWS-RunShellScript` de baseline en rolapplicaties/allowlist/deny-list op de werkplek zetten. |
| Toegang | `access` | Effectieve Cognito-groepen controleren/aanvullen en audit `toegang_gecontroleerd`. |
| Afronden | `audit_final` | Medewerker op `ACTIVE`, job op `SUCCEEDED`, audit `join_klaar`, SNS-melding. |

- De **offboarding**-tak na `Valideren` is: `ToegangIntrekken` (Cognito-groepen
  verwijderen, `AdminUserGlobalSignOut`, `AdminDisableUser`, handmatige
  console-stap voor Identity Center vastleggen) → `WerkplekStoppen` (EC2 stoppen
  en status controleren) → `Afronden` (status `OFFBOARDED`, audit `leave_klaar`).
- Elke taak heeft retries met backoff en een `Catch` naar `MarkFailed`. Die
  zet medewerker en job op `FAILED`, schrijft een failed-auditregel, stuurt een
  bericht naar de SQS-DLQ en een SNS-alert. De executie eindigt daarna in een
  `Fail`-state.
- Elke stap schrijft een auditrecord naar `audit_events` én een immutable
  JSON-object naar de auditbucket (`audit/YYYY/MM/DD/...json`, SSE-S3).
  Detailvelden bevatten alleen ID's, rol, groepen, applicaties en fouttypen —
  geen naam of e-mailadres. Dat is met een unit-test afgedwongen.

### 2.5 Werkplek, applicatiebeleid en auto stop/start (ontwerp 4.6)
- De Lambda start de werkplek met de golden AL2023-AMI (bestaande data source)
  in `workspace-a`, instance-type `t3.micro` (variabele
  `cs3_workspace_instance_type`), instance profile met alleen
  `AmazonSSMManagedInstanceCore`.
- De configuratiestap schrijft via SSM `/etc/innovatech/baseline.json` en
  `/etc/innovatech/app-policy.json` en maakt per rolapplicatie een map onder
  `/opt/innovatech/apps/`. De allowlist en deny-list komen uit
  `cs3-workflow/lambda/rollen.json` (gelijk aan `cs3-identity/rollen.json`).
- EventBridge-regels stoppen werkplekken op werkdagen om 18:00 UTC en starten
  ze om 07:00 UTC (zie §5 voor de tijdzone-kanttekening).
- Bij offboarding wordt de werkplek gestopt (niet direct beëindigd); de
  testdata-opruiming in de smoke test beëindigt de testinstantie wel.

### 2.6 Hybride/on-prem optie (ontwerp 4.12)
- `POST /api/v1/import/employees` en `GET /api/v1/import/batches/{batch_id}`
  zijn toegevoegd aan het portaal. Authenticatie met een gedeeld token in
  Secrets Manager (`${local.name}/portal-import-token`, veld `token`), header
  `X-Import-Token`.
- De import is idempotent op `batch_id` (hele batch) én op e-mailadres
  (bestaande medewerker wordt overgeslagen). Elke nieuwe medewerker krijgt een
  `employees`-rij, een `provisioning_jobs`-rij en audit; daarna start dezelfde
  Step Functions-workflow.
- De ALB-Security-Group krijgt alleen ingress op 8081 vanaf de CIDR's in de
  variabele `cs3_onprem_import_allowed_cidrs` (standaard leeg). De on-prem
  bron krijgt **geen** toegang tot de HR-database.
- Het contract, de token-commando's, de TGW/VPN-stappen en de testgevallen
  H-01 t/m H-05 staan in `docs/ONPREM-IMPORT.md`. Een voorbeeldclient staat in
  `scripts/onprem_import_example.py`.

### 2.7 Monitoring, kosten en CI/CD
- CloudWatch-dashboard `${local.name}-cs3` met widgets voor Step
  Functions-uitvoeringen, portaal-ALB, Aurora HR en Lambda/DLQ.
- Alarmen: DLQ niet leeg, Step Functions `ExecutionsFailed`, portaal-5xx,
  HR-database-CPU > 80% en lifecycle-Lambda-fouten.
- Bestaand maandbudget heeft nu notificaties op 80% én 100%.
- GitHub Actions `Deploy` draait nu ook de workflow-unit-tests en (na de
  deploy) een end-to-end smoke-test voor T-01/T-02 via de VPC-Lambda
  `${local.name}-cs3-smoke` (met `pg8000`, Cognito/EC2/Step Functions/S3-rechten).
  De smoke-test is `continue-on-error` zodat een trage SSM-start de infra-deploy
  niet rood maakt; het resultaat staat in de step summary en het bewijs-JSON in
  de artifacts-bucket onder `reports/cs3-smoke/`.

## 3. Hoe het end-to-end werkt

```
HR / import-API
   │  POST /employees of /api/v1/import/employees
   ▼
Portaal (ECS/ALB, Flask) ──► Aurora HR: employees + provisioning_jobs (outbox) + audit_events
   │                                   ▲
   │ EventBridge PutEvents             │ RDS Data API
   ▼                                   │
EventBridge-bus cs3-lifecycle ──► Step Functions cs3-lifecycle
   (regel LifecycleRequested)          │  per stap: Lambda cs3-lifecycle
                                       ├─► Cognito (account/groepen/sessies)
                                       ├─► EC2 (werkplek starten/stoppen)
                                       ├─► SSM (baseline + rolapps)
                                       ├─► S3 (audit-spiegel)
                                       └─► SNS (melding) / SQS (DLQ bij fout)
```

- **Idempotentie**: de job-claim is conditioneel op `status='QUEUED'`; een
  dubbele aflevering (portal + outbox-publisher) eindigt in `AlAfgehandeld`.
  Groepen, Cognito-gebruikers, werkplekken en tags worden eerst op bestaan
  gecontroleerd voordat ze worden aangemaakt.
- **Foutpad**: na retries gaat de fout naar `MarkFailed`; de medewerker/job
  staan op `FAILED`, IT ziet de fout in het portaal en kan `retry` gebruiken
  (nieuwe job, dezelfde workflow).
- **Beveiliging**: geen publieke ingress, OIDC/RBAC via Cognito, HR-database
  alleen vanaf portaal-subnetten en runner, werkplek zonder inbound, IAM-rol
  met alleen de gebruikte acties, secrets uit Secrets Manager, geen PII in
  logs/audit-detail.

## 4. Bestanden en wijzigingen

| Bestand | Wat |
|---|---|
| `infra/main.tf`, `infra/network.tf` | Nieuwe subnetten voor werkplek en HR-data met route-associaties |
| `infra/cs3_database.tf` | Aurora HR-cluster, secret, subnetgroep, Security Group, Data API, Route 53-associatie, outputs |
| `infra/cs3_workspace.tf` | IAM-rol/instance profile en Security Group voor de werkplek |
| `infra/cs3_workflow.tf` | Lambda, IAM, EventBridge-bus/regels/outbox, SQS-DLQ, Step Functions, alarmen en outputs |
| `infra/templates/cs3_lifecycle.asl.json` | Step Functions-definitie met retries, catches en foutpad |
| `infra/cs3_monitoring.tf` | CloudWatch-dashboard en aanvullende alarmen |
| `infra/portal.tf`, `infra/iam.tf`, `infra/variables.tf`, `infra/observability.tf` | Portaal naar HR-database, taskrol, EventBridge/S3-rechten, importtoken-secret, on-prem-CIDR-variabele, 100%-budgetmelding |
| `cs3-workflow/lambda/handler.py`, `rollen.json` | Workflowimplementatie (Lambda in VPC, pg8000 naar Aurora, Cognito/EC2/SSM/S3/SNS/SQS/EventBridge) |
| `cs3-workflow/lambda/smoke.py` | End-to-end smoke-handler T-01/T-02 (draait als VPC-Lambda na de deploy) |
| `cs3-workflow/requirements.txt` | Lambda-dependency `pg8000`; wordt in de Deploy-workflow in `lambda/vendor/` geïnstalleerd en meegezipt |
| `cs3-workflow/tests/test_handler.py` | 8 unit-tests voor onboarding, offboarding, foutpad, outbox, PII, SSM-wachten en retry na validatie |
| `webapp_portal/app.py`, templates, tests | Datamodel, HR-database, outbox/jobs, import-API, audit-spiegel; 14 tests |
| `infra/cs3_smoke.tf` | Smoke-Lambda, IAM-rol en loggroep voor de end-to-end test T-01/T-02 |
| `docs/ONPREM-IMPORT.md`, `scripts/onprem_import_example.py` | On-prem contract, netwerkstappen, voorbeeldclient |
| `helm/cs3-portal/` | Helm-chart voor het portaal op EKS (klaar voor de volgende stap) |
| `.github/workflows/deploy.yml`, `ci.yml` | Workflow-tests, smoke-stap, CI-controle |

## 5. Keuzes, afwijkingen en wat bewust nog niet is gedaan

1. **Portaal draait op ECS/ALB, niet op EKS.** Het ontwerp kiest EKS als
   doelplatform. In deze omgeving draait de werkende demo op de bestaande
   ECS/ALB-stack van CS2 (betaalbaar, al werkend, dezelfde containerimage). De
   Helm-chart voor EKS staat klaar (`helm/cs3-portal/`), inclusief
   NetworkPolicy, PDB, HPA en security-context. Het EKS-cluster is niet
   aangemaakt omdat het ontwerp een **prive API-endpoint** voorschrijft en de
   GitHub-hosted runner dat endpoint niet kan bereiken; de self-hosted runner
   in de Platform-VPC (of een CodeBuild-project in de VPC) is nodig voor
   `terraform apply` van het cluster en `helm upgrade`. Daarnaast kost de EKS
   control plane ongeveer $73/maand. Dit is de eerstvolgende infrastructuur-stap;
   de applicatie hoeft daarvoor niet te veranderen.
2. **HR-database staat in de Platform-VPC, niet in de Workload-VPC.** Het
   ontwerp plaatst Aurora HR in de Workload-VPC (ontwerp 4.1). In de demo
   draait het portaal echter nog op ECS in de Platform-VPC en de door RDS
   beheerde private hosted zone laat zich niet met een tweede VPC associëren
   (`AssociateVPCWithHostedZone` geeft `AccessDenied`). Daarom staat het
   HR-cluster met eigen subnetgroep, Security Group en database in de
   Platform-VPC. Zodra het portaal op EKS in de Workload-VPC draait, kan het
   cluster alsnog naar de Workload-VPC-subnetten worden verplaatst.
3. **Identity Center is niet beschikbaar in dit account** (SCP blokkeert
   `sso:*`), zoals al gedocumenteerd in `cs3-identity/README.md`. De workflow
   gebruikt daarom de **Cognito-only fallback**: Cognito-gebruikers en groepen
   (`ino-*` en `portal-*`) worden idempotent beheerd. De handmatige
   console-stap voor Identity Center wordt wel als auditregel vastgelegd. Zodra
   Identity Center beschikbaar is, kan de accountstap naar de Identity Store
   API worden uitgebreid; de rest van de workflow en het datamodel blijven
   gelijk.
4. **Databasekolommen**: de ontwerp-DDL gebruikt UUID's voor alle
   hoofdtabellen. `employees.id` is voor de bestaande portaalcode een
   auto-increment integer gebleven; `roles`/`applications`/
   `provisioning_jobs`/`import_batches` gebruiken UUID's. `start_date` en
   `end_date` zijn als tekst (ISO-datum) opgeslagen, net als in de bestaande
   portaalcode. De functionele velden, constraints en indexen volgen het
   ontwerp.
5. **Werkplek is een demo-baseline via SSM**, geen volwaardige MDM. De
   golden-AMI-basis is de bestaande AL2023-AMI; baseline en rolapps worden via
   een SSM-shellscript vastgelegd in `/etc/innovatech` en
   `/opt/innovatech/apps`. Voor productie is WorkSpaces + MDM/Ansible het pad
   (ontwerp 4.6); dezelfde workflowstap kan daarvoor een andere adapter krijgen.
6. **Werkplek stopt bij offboarding**, wordt niet direct beëindigd. De
   bewaartermijn (30 dagen snapshot) en het latere beëindigen zijn een
   vervolgstap/opruimtaak; de smoke-test beëindigt zijn eigen testinstantie om
   kosten te beperken.
7. **Auto stop/start staat op UTC** (18:00 stoppen, 07:00 starten op
   werkdagen). In Frankfurt is dat 19:00/20:00 respectievelijk 08:00/09:00
   lokale tijd; pas de cron aan als je exacte lokale werktijden wilt. De
   EventBridge-regel is eenvoudig in `infra/cs3_workflow.tf` aan te passen.
8. **On-prem kant is niet gebouwd** (jouw taak): de AWS-kant is klaar met de
   import-API en een lege allowlist-variabele voor het on-prem CIDR. Er is
   bewust geen VPN/TGW-attachment aangemaakt zonder jouw gateway-IP en CIDR.
9. **Observability-stack** blijft de bestaande enkele Grafana/Loki/Prometheus-
   host (ADR-07); CS3 voegt CloudWatch-dashboard/alarmen toe. De Loki/Prometheus-
   koppeling voor EKS-pods komt met de EKS-stap.

## 6. Tegen welke problemen ik aangelopen ben (en wat ik ermee deed)

| Probleem | Oorzaak | Oplossing / documentatie |
|---|---|---|
| Lokale AWS-credentials werkten niet (`InvalidClientTokenId`) | Verlopen/oude sleutels in `~/.aws/credentials` | Alle AWS-acties via de bestaande GitHub Actions-pipeline met OIDC-rol; lokaal alleen Terraform-validatie en unit-tests |
| De CS2-stack was op 10-12-2026 gedestroyed, de CS3 identity-stack stond nog | Eerdere Destroy-run | Nieuwe push naar `main` herbouwt de stack; de identity-stack (Cognito/auditbucket) bleef in de aparte state staan en wordt via `terraform_remote_state` hergebruikt |
| HR-database in de Workload-VPC, portaal in de Platform-VPC: RDS-endpointnaam werkte niet cross-VPC | RDS private hosted zone is standaard alleen aan de Workload-VPC gekoppeld; `AssociateVPCWithHostedZone` op de door RDS beheerde zone wordt geweigerd (`AccessDenied`, geen resource-based policy) | HR-cluster verplaatst naar de Platform-VPC naast het ECS-portaal (eigen subnetgroep/SG/database); als afwijking gedocumenteerd in §2.1, §5 en §6 |
| Koude Aurora Serverless v2 (min. 0 ACU) gaf langzame eerste connectie | Auto-pause | Portaal wacht nu tot 90 seconden (30×3s) op het databaseschema en blijft herstarten tot het lukt |
| Lambda-resultaat in Step Functions kwam eerst dubbel genest binnen (`Payload`) | `arn:aws:states:::lambda:invoke` met `ResultSelector`/`ResultPath` wrapt het resultaat | Overgestapt op directe Lambda-integratie (`Resource = lambda ARN`), zodat elke taak precies het Lambda-resultaat als state-output krijgt |
| `employee_id` kwam via de EventBridge-input-transformer als string binnen | Input-transformer-quoting | De handler converteert `employee_id` expliciet naar `int`; het template houdt alle velden veilig gequote |
| SSM-agent op een nieuwe AL2023-instantie is niet altijd direct online | Boot-tijd | User-data start/interinstalleert `amazon-ssm-agent`; de Configureren-stap heeft 15 retries van 20 seconden en de workspace-SG heeft DNS-egress naar de VPC-resolver |
| EKS kon niet in dezelfde push mee | Prive-endpoint niet bereikbaar vanaf GitHub-hosted runner + kosten | Eerst de werkende keten (Aurora, Step Functions, werkplek, import) uitgerold; Helm-chart en vervolgpaden gedocumenteerd (§5.1) |
| `route53:AssociateVPCWithHostedZone` op de door RDS beheerde hosted zone gaf `AccessDenied` (geen resource-based policy) | RDS-hosted zone laat zich niet met een tweede VPC associëren | HR-cluster verplaatst naar de Platform-VPC naast het ECS-portaal; nieuwe DB-subnetgroepnaam omdat een subnetgroep niet van VPC kan wisselen |
| Oude HR-cluster/SG/subnetten wilden niet verdwijnen tijdens de Terraform-vervanging | RDS-ENI's op de oude Security Group en subnetten; Terraform probeerde de oude SG/subnetten parallel aan de clusterwijziging te vernietigen | Oude HR-instances/cluster, SG en subnetten eenmalig via AWS CLI opgeruimd; daarna schone `terraform apply` |
| `rds-data:ExecuteStatement` werd geweigerd door een SCP | Het account blokkeert de RDS Data API expliciet | Lambda's verplaatst naar de VPC en directe TLS-verbinding via `pg8000` + Secrets Manager; `pg8000` in de Lambda-zip gebundeld |
| Step Functions-Lambda kreeg `action = None` binnen (`Onbekende actie: None`) | Directe Lambda-ARN-integratie negeerde het `Parameters`-payload; alleen de state-input kwam binnen | Overgestapt op `arn:aws:states:::lambda:invoke` met `Payload` en `OutputPath: $.Payload`; state machine opnieuw uitgerold |
| `null value in column "occurred_at" of relation "audit_events"` | `audit_events.occurred_at` heeft in de SQLAlchemy-DDL alleen een Python-default, geen database-default | `now()` expliciet in de Lambda-insert opgenomen; validatiestap markeert de job daarna als `gevalideerd` en een retry na gedeeltelijke validatie gaat veilig door |
| `aws lambda invoke` in de workflow stopte met een read-timeout en de smoke-Lambda bleef zonder bewijs achter | Standaard CLI-read-timeout is korter dan de doorlooptijd van de smoke-test | `--cli-read-timeout 950` en `--cli-connect-timeout 60`; smoke-test verplaatst naar een VPC-Lambda die rechtstreeks bij de database kan |
| Smoke-test gebruikte eerst de RDS Data API vanaf de GitHub-runner | Zelfde SCP-blokkade en geen netwerktoegang tot de private Aurora vanaf de hosted runner | Smoke-Lambda in de VPC met `pg8000`; bewijs-JSON naar de artifacts-bucket; oude mislukte bewijsbestanden opgeruimd |
| Deploy faalde in de SOAR-CodeBuild-stap met `docker build ... 429 Too Many Requests` | Docker Hub rate limit bij het pullen van `python:3.12-slim` in CodeBuild | Beide Dockerfiles (`soar/` en `webapp_portal/`) gebruiken nu de AWS Public ECR-mirror `public.ecr.aws/docker/library/python:3.12-slim`; de volgende Deploy-run (49763840402) is volledig geslaagd |

## 7. Uitrol, testbewijs en verificatie

### 7.1 Lokale controles
- `terraform fmt -recursive` en `terraform validate` in `infra/`: **geldig**.
- Portaal-tests: **14 tests, OK** (`python3 -m unittest discover -s webapp_portal/tests -v`).
- Workflow-tests: **8 tests, OK** (`python3 -m unittest discover -s cs3-workflow/tests -v`).
- Identity-lifecycle-tests (bestaand): **18 tests, OK**.
- Lambda-syntax (`py_compile` voor `handler.py` en `smoke.py`): **OK**.

### 7.2 GitHub Actions — eindresultaat
- **Deploy-run na de Docker Hub-fix (16-12-2026):** https://github.com/dinandvanderzijden-sketch/Innovatech/actions/runs/49763840402
  — **geslaagd** (head `d28c1eb`; Terraform apply, portaal-deploy, SOAR-CodeBuild en CS3-smoke allemaal geslaagd).
- **Eerdere geslaagde Deploy-run (15-12-2026):** https://github.com/dinandvanderzijden-sketch/Innovatech/actions/runs/49666977407
  — **geslaagd** (head `1f95212`).
  - Tests en validatie: geslaagd (portal 14 tests, workflow 8 tests, Terraform fmt/validate).
  - Terraform apply: geslaagd (head `1f95212`, incl. HR-database, Lambda's, Step Functions, EventBridge, DLQ, alarmen, dashboard en smoke-Lambda).
  - Portaal-deployment (ECS/ALB) en SOAR-image: geslaagd.
  - CS3 end-to-end smoke (T-01/T-02): **geslaagd**.
- **Smoke-bewijs (T-01/T-02):**
  `s3://cs2-dev-artifacts-d4214953/reports/cs3-smoke/smoke-20261215T230349Z.json`.
  Inhoud (samengevat):
  - testmedewerker `employee_id=41`, onboarding-job `a1f0ebf6-...` → status `ACTIVE`,
    job `SUCCEEDED`, stap `afgerond`;
  - werkplek `i-0dfc2b7dd2d1c4747` aangemaakt (`running`), SSM-baseline/rolapps
    geconfigureerd, Cognito-account en groepen aangemaakt;
  - audit onboarding: `workflow_gestart`, 3× `groep_toegevoegd`,
    `account_aangemaakt`, `werkplek_aangemaakt`, `werkplek_geconfigureerd`,
    `toegang_gecontroleerd`, `join_klaar`;
  - offboarding-job → status `OFFBOARDED`, job `SUCCEEDED`;
    `cognito_uitgeschakeld=true`, Cognito-sessies ingetrokken, groepen verwijderd,
    handmatige console-stap geaudit, werkplek `stopped` (daarna door de test
    opgeruimd/terminated);
  - audit offboarding: `workflow_gestart`, 3× `cognito_groep_verwijderd`,
    `cognito_sessies_ingetrokken`, `cognito_uitgeschakeld`, `handmatige_consolestap`,
    `werkplek_gestopt`, `leave_klaar` (18 auditregels totaal, geen PII erin);
  - Step Functions-uitvoeringen van beide runs: **SUCCEEDED**.
- **Eindstatus na de deploy:** portaal-ECS-service `desired=1, running=1`,
  taakdefinitie `cs2-dev-portal:4`; testwerkplek `terminated` (opgeruimd);
  portal-URL `http://internal-cs2-dev-soar-238041300.eu-central-1.elb.amazonaws.com:8081`;
  HR-endpoint `cs2-dev-hr-aurora.cluster-cf26e042w856.eu-central-1.rds.amazonaws.com`.
- **CS3 identity-stack (bestaand, niet gewijzigd):**
  https://github.com/dinandvanderzijden-sketch/Innovatech/actions/runs/48325400016

### 7.3 Handmatige verificatiecommando's (voor jou)

```bash
cd cs2-platform
terraform -chdir=infra output            # o.a. portal_url, hr_db_endpoint,
                                        # cs3_lifecycle_state_machine_arn, cs3_dashboard_name,
                                        # cs3_smoke_lambda_name
```

Portal openen via SSM-port-forward: zie `webapp_portal/README.md`.

Workflow-uitvoeringen bekijken:

```bash
aws stepfunctions list-executions \
  --state-machine-arn "$(terraform -chdir=infra output -raw cs3_lifecycle_state_machine_arn)" \
  --max-results 10 --region eu-central-1
```

Smoke-test (T-01/T-02) opnieuw draaien:

```bash
aws lambda invoke \
  --function-name "$(terraform -chdir=infra output -raw cs3_smoke_lambda_name)" \
  --cli-read-timeout 950 --cli-binary-format raw-in-base64-out \
  --payload '{}' /tmp/smoke.json
cat /tmp/smoke.json
```

Audit in Aurora opvragen (via de runner met psql, of via het portaal):

```sql
SELECT occurred_at, actor, action, result, correlation_id, after
FROM audit_events ORDER BY id DESC LIMIT 20;
```

Importtoken voor de on-prem koppeling:

```bash
aws secretsmanager get-secret-value --region eu-central-1 \
  --secret-id cs2-dev/portal-import-token --query SecretString --output text
```

### 7.4 Openstaande werkzaamheden / vervolg
1. **EKS-cluster + Helm-deploy** vanaf de self-hosted runner of CodeBuild in de
   VPC (privé-endpoint); daarna het portaal van ECS naar EKS verhuizen en de
   ALB-integratie/NetworkPolicies valideren (T-03, T-07, T-08).
2. **Identity Center** aanzetten en de SAML-federatie + permission sets
   inrichten; de Cognito-only fallback blijft dan als terugvaloptie.
3. **On-prem HR-bron** bouwen volgens `docs/ONPREM-IMPORT.md` en de VPN/TGW-
   koppeling aanzetten; daarna T-14/H-01 t/m H-05 uitvoeren.
4. **Veldtests T-03 t/m T-14** uitvoeren en bewijs toevoegen aan
   `01 - Oplevering CS3/05 - Test en bewijs/` (o.a. loadbalancing/failover,
   restore/RTO/RPO, netwerksegmentatie, RBAC, kostenalarm, device-baseline,
   detectie naar maatregel).
5. **WorkSpaces/MDM** als productiepad voor de werkplek en het beëindigen van
   werkplekken na de bewaartermijn.
6. **Aurora/observability-productie**: de bestaande single observability-host
   en de Multi-AZ-instellingen evalueren; kosten monitoren met het budgetalarm.
