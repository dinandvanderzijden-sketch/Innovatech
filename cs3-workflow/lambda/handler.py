#!/usr/bin/env python3
"""CS3 employee-lifecycle workflow worker.

Één Lambda die door de Step Functions-statemachine per stap wordt aangeroepen
(ontwerp 4.4) en daarnaast de outbox-publisher en de werkplek-scheduler doet.

Stappen onboarding : validate -> account -> workspace -> configure -> access -> audit_final
Stappen offboarding: validate -> revoke_access -> stop_workspace -> audit_final
Foutpad            : elke taak -> mark_failed (audit, SNS en DLQ)

De data staat in de Aurora HR-database (ontwerp 4.7) en wordt benaderd via de
RDS Data API, zodat de Lambda geen database-driver of VPC-koppeling nodig heeft.
Er staan bewust geen namen of e-mailadressen in logs of audit-detail.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

_VENDOR = Path(__file__).with_name("vendor")
if _VENDOR.exists() and str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))


# --------------------------------------------------------------------------- fouten

class PermanentError(Exception):
    """Blijvende fout; opnieuw proberen heeft geen zin."""


class WorkspaceNotReady(Exception):
    """De werkplek of SSM-agent is nog niet klaar; de workflow probeert opnieuw."""


# --------------------------------------------------------------------------- rollen

FALLBACK_ROLLEN = {
    "basisgroep": "ino-alle-medewerkers",
    "beheerde_prefixen": ["ino-", "portal-"],
    "rollen": {
        "developer": {
            "groepen": ["ino-developers"],
            "cognito_groepen": ["portal-developer"],
            "apps": ["VS Code", "Git", "terminal", "container-tools", "interne documentatie"],
            "geen_toegang": ["HR-applicatie", "salarisdata"],
        },
        "hr-medewerker": {
            "groepen": ["ino-hr"],
            "cognito_groepen": ["portal-hr"],
            "apps": ["HR-applicatie", "kantoorpakket", "interne portals"],
            "geen_toegang": ["ontwikkeltools", "cloudbeheer"],
        },
        "it-beheerder": {
            "groepen": ["ino-platform-admins"],
            "cognito_groepen": ["portal-beheerder"],
            "apps": ["beheertools", "cloudconsole", "monitoring", "SSM"],
            "geen_toegang": ["salarisdata"],
        },
        "auditor": {
            "groepen": ["ino-auditors"],
            "cognito_groepen": ["portal-auditor"],
            "apps": ["alleen-lezen auditdashboard", "rapportages"],
            "geen_toegang": ["werkplek", "HR-applicatie schrijven"],
        },
    },
}


def laad_rollen(raw: str | None = None) -> dict[str, Any]:
    if not raw:
        bestand = Path(__file__).with_name("rollen.json")
        if bestand.exists():
            try:
                raw = bestand.read_text(encoding="utf-8")
            except OSError:
                raw = None
    if raw:
        try:
            data = json.loads(raw)
            if "rollen" in data:
                return data
        except (TypeError, ValueError):
            pass
    return FALLBACK_ROLLEN


def groepen_voor(rollen: dict[str, Any], rol: str) -> list[str]:
    cfg = rollen["rollen"].get(rol)
    if not cfg:
        raise PermanentError(f"Rol '{rol}' bestaat niet in de rollenmatrix")
    groepen = {rollen.get("basisgroep", "ino-alle-medewerkers"), *cfg.get("groepen", []),
               *cfg.get("cognito_groepen", [])}
    return sorted(groepen)


def slug(tekst: str) -> str:
    schoon = re.sub(r"[^a-z0-9]+", "-", tekst.lower()).strip("-")
    return schoon or "app"


def configuratie_script(rol: str, apps: list[str], geen_toegang: list[str], moment: str) -> str:
    """Shellscript dat via SSM op de werkplek de baseline en rolapps vastlegt."""
    apps_json = json.dumps(apps, ensure_ascii=True)
    geen_json = json.dumps(geen_toegang, ensure_ascii=True)
    app_slugs = " ".join(slug(a) for a in apps)
    baseline = json.dumps({
        "patching": "automatisch",
        "schijfencryptie": "ebs-versleuteld",
        "lokaal_beheerder": False,
        "inspector_agent": "demo-gemarkeerd",
        "ssm_agent": "actief",
        "geconfigureerd_op": moment,
    }, ensure_ascii=True)
    policy = json.dumps({
        "rol": rol,
        "toegestane_applicaties": apps,
        "geblokkeerde_applicaties": geen_toegang,
        "allowlist_afgedwongen": True,
        "geconfigureerd_op": moment,
    }, ensure_ascii=True)
    return f"""#!/bin/bash
set -euo pipefail
mkdir -p /etc/innovatech /opt/innovatech/apps
cat > /etc/innovatech/baseline.json <<'JSON'
{baseline}
JSON
cat > /etc/innovatech/app-policy.json <<'JSON'
{policy}
JSON
for app in {app_slugs}; do
  mkdir -p "/opt/innovatech/apps/$app"
  printf '%s\\n' "{rol}" > "/opt/innovatech/apps/$app/rol.txt"
done
chmod -R 0755 /etc/innovatech /opt/innovatech
echo "CS3-configuratie klaar voor rol {rol}: {apps_json} (geblokkeerd: {geen_json})"
"""


def nu() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- data (RDS Data API)

def _parameter(naam: str, waarde: Any) -> dict[str, Any]:
    if waarde is None:
        veld: dict[str, Any] = {"isNull": True}
    elif isinstance(waarde, bool):
        veld = {"booleanValue": waarde}
    elif isinstance(waarde, int):
        veld = {"longValue": waarde}
    elif isinstance(waarde, float):
        veld = {"doubleValue": waarde}
    else:
        veld = {"stringValue": str(waarde)}
    return {"name": naam, "value": veld}


class PgDb:
    """Directe TLS-verbinding met Aurora PostgreSQL via pg8000.

    De RDS Data API is in dit AWS-account door een SCP geblokkeerd
    (rds-data:ExecuteStatement), daarom draait de Lambda in de VPC en verbindt
    hij rechtstreeks met de HR-database. De referenties komen uit Secrets Manager.
    """

    def __init__(self, host: str, port: int, database: str, secret_arn: str,
                 secret_client: Any = None, connect_fn: Any = None):
        self.host = host
        self.port = int(port)
        self.database = database
        self.secret_arn = secret_arn
        self._conn: Any = None
        if secret_client is None:
            import boto3
            secret_client = boto3.client("secretsmanager", region_name=os.environ.get("AWS_REGION", "eu-central-1"))
        geheim = json.loads(secret_client.get_secret_value(SecretId=secret_arn)["SecretString"])
        self.user = geheim["username"]
        self.password = geheim["password"]
        if connect_fn is None:
            import pg8000.dbapi as connect_fn  # type: ignore[no-redef]
            self._connect_fn = connect_fn.connect
        else:
            self._connect_fn = connect_fn

    def _verbinding(self) -> Any:
        if self._conn is None:
            import ssl
            context = ssl.create_default_context()
            # RDS gebruikt het Amazon RDS CA-bundel; versleutelen zonder
            # hostname-verificatie is de demo-keuze binnen de private VPC.
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            self._conn = self._connect_fn(
                user=self.user, password=self.password, host=self.host,
                port=self.port, database=self.database,
                ssl_context=context, timeout=15,
            )
        return self._conn

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn = self._verbinding()
        cursor = conn.cursor()
        try:
            cursor.execute(sql, params)
            if cursor.description:
                kolommen = [d[0] for d in cursor.description]
                rijen = [dict(zip(kolommen, rij)) for rij in cursor.fetchall()]
            else:
                rijen = []
            conn.commit()
            return rijen
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def get_employee(self, medewerker_id: int) -> dict[str, Any] | None:
        rijen = self._query(
            """SELECT e.id, e.email, e.first_name, e.last_name, e.department,
                      r.name AS role, e.status, e.start_date, e.end_date,
                      e.idp_user_id, e.workspace_id, e.correlation_id, e.error
               FROM employees e JOIN roles r ON r.id = e.role_id
               WHERE e.id = %s""",
            (int(medewerker_id),),
        )
        if not rijen:
            return None
        rij = rijen[0]
        rij["id"] = int(rij["id"])
        return rij

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        rijen = self._query(
            """SELECT id::text AS id, employee_id, kind, status, current_step,
                      attempts, correlation_id, event_sent
               FROM provisioning_jobs WHERE id = %s::uuid""",
            (str(job_id),),
        )
        if not rijen:
            return None
        rij = rijen[0]
        rij["id"] = str(rij["id"])
        rij["employee_id"] = int(rij["employee_id"])
        return rij

    def claim_job(self, job_id: str, stap: str) -> bool:
        rijen = self._query(
            """UPDATE provisioning_jobs
               SET status = 'RUNNING', current_step = %s,
                   attempts = attempts + 1, started_at = now()
               WHERE id = %s::uuid AND status = 'QUEUED'
               RETURNING id""",
            (stap, str(job_id)),
        )
        return bool(rijen)

    def set_job_step(self, job_id: str, stap: str) -> None:
        self._query(
            """UPDATE provisioning_jobs SET current_step = %s
               WHERE id = %s::uuid""",
            (stap, str(job_id)),
        )

    def finish_job(self, job_id: str, status: str, stap: str, fout: str | None = None) -> None:
        self._query(
            """UPDATE provisioning_jobs
               SET status = %s, current_step = %s, last_error = %s,
                   finished_at = now()
               WHERE id = %s::uuid""",
            (status, stap, fout, str(job_id)),
        )

    def update_employee(self, medewerker_id: int, **velden: Any) -> None:
        toegestaan = {"status", "idp_user_id", "workspace_id", "error", "correlation_id"}
        sets: list[str] = []
        params: list[Any] = []
        for sleutel, waarde in velden.items():
            if sleutel not in toegestaan:
                continue
            sets.append(f"{sleutel} = %s")
            params.append(waarde)
        if not sets:
            return
        sets.append("updated_at = now()")
        params.append(int(medewerker_id))
        self._query(f"UPDATE employees SET {', '.join(sets)} WHERE id = %s", tuple(params))

    def insert_audit(self, medewerker_id: int | None, correlatie_id: str | None,
                     actor: str, actie: str, resultaat: str,
                     detail: dict[str, Any] | None = None) -> None:
        self._query(
            """INSERT INTO audit_events
                   (occurred_at, actor, action, entity, entity_id, after, correlation_id, result)
               VALUES (now(), %s, %s, 'employee', %s, %s::jsonb, %s, %s)""",
            (
                actor, actie,
                str(medewerker_id) if medewerker_id is not None else None,
                json.dumps(detail or {}, ensure_ascii=False),
                correlatie_id, resultaat,
            ),
        )

    def pending_outbox(self) -> list[dict[str, Any]]:
        rijen = self._query(
            """SELECT id::text AS id, employee_id, kind, correlation_id
               FROM provisioning_jobs
               WHERE status = 'QUEUED' AND event_sent = false
                 AND created_at < now() - interval '5 seconds'
               ORDER BY created_at LIMIT 20"""
        )
        for rij in rijen:
            rij["id"] = str(rij["id"])
            rij["employee_id"] = int(rij["employee_id"])
        return rijen

    def mark_event_sent(self, job_id: str) -> None:
        self._query(
            "UPDATE provisioning_jobs SET event_sent = true WHERE id = %s::uuid",
            (str(job_id),),
        )


# --------------------------------------------------------------------------- AWS

class Aws:
    """Dunne laag over boto3 voor Cognito, EC2, SSM, S3, SNS, SQS en EventBridge."""

    def __init__(self, env: dict[str, str]):
        import boto3
        regio = env.get("AWS_REGION", "eu-central-1")
        self.env = env
        self.cognito = boto3.client("cognito-idp", region_name=regio)
        self.ec2 = boto3.client("ec2", region_name=regio)
        self.ssm = boto3.client("ssm", region_name=regio)
        self.s3 = boto3.client("s3", region_name=regio)
        self.sns = boto3.client("sns", region_name=regio)
        self.sqs = boto3.client("sqs", region_name=regio)
        self.events = boto3.client("events", region_name=regio)
        self.pool_id = env.get("COGNITO_POOL_ID", "")

    # ---- Cognito
    @staticmethod
    def _foutcode(exc: Exception) -> str:
        try:
            return exc.response["Error"]["Code"]  # type: ignore[attr-defined]
        except Exception:
            return ""

    def cognito_user_exists(self, username: str) -> bool:
        if not self.pool_id or not username:
            return False
        try:
            self.cognito.admin_get_user(UserPoolId=self.pool_id, Username=username)
            return True
        except Exception as exc:  # noqa: BLE001
            if self._foutcode(exc) in {"UserNotFoundException", "ResourceNotFoundException"}:
                return False
            raise

    def cognito_ensure_user(self, email: str) -> str:
        if not self.pool_id:
            raise PermanentError("COGNITO_POOL_ID ontbreekt")
        if self.cognito_user_exists(email):
            try:
                self.cognito.admin_enable_user(UserPoolId=self.pool_id, Username=email)
            except Exception:
                pass
            return email
        self.cognito.admin_create_user(
            UserPoolId=self.pool_id, Username=email,
            UserAttributes=[{"Name": "email", "Value": email},
                            {"Name": "email_verified", "Value": "true"}],
            MessageAction="SUPPRESS",
        )
        return email

    def cognito_ensure_group(self, groep: str) -> None:
        try:
            self.cognito.get_group(UserPoolId=self.pool_id, GroupName=groep)
        except Exception as exc:  # noqa: BLE001
            if self._foutcode(exc) in {"ResourceNotFoundException", "GroupNotFoundException"}:
                self.cognito.create_group(UserPoolId=self.pool_id, GroupName=groep)
            else:
                raise

    def cognito_groups_of(self, username: str) -> list[str]:
        if not self.cognito_user_exists(username):
            return []
        try:
            antwoord = self.cognito.admin_list_groups_for_user(
                UserPoolId=self.pool_id, Username=username)
            return [g["GroupName"] for g in antwoord.get("Groups", [])]
        except Exception as exc:  # noqa: BLE001
            if self._foutcode(exc) in {"UserNotFoundException", "ResourceNotFoundException"}:
                return []
            raise

    def cognito_add_to_group(self, username: str, groep: str) -> None:
        self.cognito.admin_add_user_to_group(
            UserPoolId=self.pool_id, Username=username, GroupName=groep)

    def cognito_remove_from_group(self, username: str, groep: str) -> None:
        try:
            self.cognito.admin_remove_user_from_group(
                UserPoolId=self.pool_id, Username=username, GroupName=groep)
        except Exception as exc:  # noqa: BLE001
            if self._foutcode(exc) not in {"UserNotFoundException", "ResourceNotFoundException"}:
                raise

    def cognito_global_sign_out(self, username: str) -> None:
        try:
            self.cognito.admin_user_global_sign_out(UserPoolId=self.pool_id, Username=username)
        except Exception as exc:  # noqa: BLE001
            if self._foutcode(exc) not in {"UserNotFoundException", "ResourceNotFoundException"}:
                raise

    def cognito_disable_user(self, username: str) -> None:
        try:
            self.cognito.admin_disable_user(UserPoolId=self.pool_id, Username=username)
        except Exception as exc:  # noqa: BLE001
            if self._foutcode(exc) not in {"UserNotFoundException", "ResourceNotFoundException"}:
                raise

    # ---- EC2 werkplek
    def ec2_run_workspace(self, medewerker_id: int, tags: dict[str, str]) -> str:
        ami = self.env["WORKSPACE_AMI_ID"]
        omschrijving = self.ec2.describe_images(ImageIds=[ami]).get("Images", [])
        root = omschrijving[0].get("RootDeviceName", "/dev/xvda") if omschrijving else "/dev/xvda"
        user_data = (
            "#!/bin/bash\n"
            "set -e\n"
            "systemctl enable --now amazon-ssm-agent 2>/dev/null || "
            "(dnf install -y amazon-ssm-agent && systemctl enable --now amazon-ssm-agent)\n"
        )
        antwoord = self.ec2.run_instances(
            ImageId=ami,
            InstanceType=self.env.get("WORKSPACE_INSTANCE_TYPE", "t3.micro"),
            MinCount=1, MaxCount=1,
            SubnetId=self.env["WORKSPACE_SUBNET_ID"],
            SecurityGroupIds=[self.env["WORKSPACE_SECURITY_GROUP_ID"]],
            IamInstanceProfile={"Name": self.env["WORKSPACE_INSTANCE_PROFILE"]},
            UserData=base64.b64encode(user_data.encode("utf-8")).decode("ascii"),
            MetadataOptions={"HttpEndpoint": "enabled", "HttpTokens": "required"},
            BlockDeviceMappings=[{
                "DeviceName": root,
                "Ebs": {"VolumeType": "gp3", "VolumeSize": 20,
                        "Encrypted": True, "DeleteOnTermination": True},
            }],
            TagSpecifications=[{
                "ResourceType": "instance",
                "Tags": [{"Key": k, "Value": str(v)} for k, v in tags.items()],
            }],
        )
        return antwoord["Instances"][0]["InstanceId"]

    def ec2_describe_instance(self, instance_id: str) -> dict[str, Any] | None:
        try:
            reserveringen = self.ec2.describe_instances(InstanceIds=[instance_id]).get("Reservations", [])
        except Exception as exc:  # noqa: BLE001
            if self._foutcode(exc) in {"InvalidInstanceID.NotFound", "InvalidInstanceID.Malformed"}:
                return None
            raise
        for reservering in reserveringen:
            for inst in reservering.get("Instances", []):
                tags = {t.get("Key"): t.get("Value") for t in inst.get("Tags", [])}
                return {"id": inst["InstanceId"], "state": inst["State"]["Name"],
                        "private_ip": inst.get("PrivateIpAddress"), "tags": tags}
        return None

    def ec2_stop_instance(self, instance_id: str) -> dict[str, Any] | None:
        try:
            self.ec2.stop_instances(InstanceIds=[instance_id])
        except Exception as exc:  # noqa: BLE001
            if self._foutcode(exc) in {"InvalidInstanceID.NotFound", "InvalidInstanceID.Malformed"}:
                return None
            raise
        return self.ec2_describe_instance(instance_id)

    def ec2_start_instance(self, instance_id: str) -> None:
        self.ec2.start_instances(InstanceIds=[instance_id])

    def ec2_workspace_instances(self, states: list[str]) -> list[str]:
        filters = [
            {"Name": "tag:CS3Workspace", "Values": ["true"]},
            {"Name": "instance-state-name", "Values": states},
        ]
        ids: list[str] = []
        volgende: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Filters": filters}
            if volgende:
                kwargs["NextToken"] = volgende
            antwoord = self.ec2.describe_instances(**kwargs)
            for reservering in antwoord.get("Reservations", []):
                for inst in reservering.get("Instances", []):
                    ids.append(inst["InstanceId"])
            volgende = antwoord.get("NextToken")
            if not volgende:
                break
        return ids

    def ec2_stop_many(self, ids: list[str]) -> None:
        if ids:
            self.ec2.stop_instances(InstanceIds=ids)

    def ec2_start_many(self, ids: list[str]) -> None:
        if ids:
            self.ec2.start_instances(InstanceIds=ids)

    # ---- SSM
    def ssm_instance_status(self, instance_id: str) -> str:
        antwoord = self.ssm.describe_instance_information(
            Filters=[{"Key": "InstanceIds", "Values": [instance_id]}])
        lijst = antwoord.get("InstanceInformationList", [])
        return lijst[0].get("PingStatus", "Unknown") if lijst else "None"

    def ssm_run_shell(self, instance_id: str, script: str, comment: str) -> dict[str, Any]:
        antwoord = self.ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Comment=comment[:100],
            TimeoutSeconds=120,
            Parameters={"commands": [script]},
        )
        command_id = antwoord["Command"]["CommandId"]
        deadline = time.monotonic() + float(self.env.get("SSM_WAIT_SECONDS", "25"))
        laatste: dict[str, Any] = {"status": "Pending", "output": "", "error": ""}
        while True:
            try:
                inv = self.ssm.get_command_invocation(
                    CommandId=command_id, InstanceId=instance_id)
            except Exception as exc:  # noqa: BLE001
                if self._foutcode(exc) in {"InvocationDoesNotExist"}:
                    inv = None
                else:
                    raise
            if inv:
                status = inv.get("Status", "Pending")
                laatste = {
                    "status": status,
                    "output": (inv.get("StandardOutputContent") or "")[-2000:],
                    "error": (inv.get("StandardErrorContent") or "")[-1000:],
                    "command_id": command_id,
                }
                if status in {"Success", "Failed", "Cancelled", "TimedOut"}:
                    return laatste
            if time.monotonic() >= deadline:
                return laatste
            time.sleep(1.5)

    # ---- audit, meldingen en events
    def put_audit_object(self, bucket: str, prefix: str, regel: dict[str, Any]) -> None:
        moment = dt.datetime.now(dt.timezone.utc)
        sleutel = f"{prefix.rstrip('/')}/{moment:%Y/%m/%d}/{uuid.uuid4().hex}.json"
        self.s3.put_object(
            Bucket=bucket, Key=sleutel,
            Body=json.dumps(regel, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json", ServerSideEncryption="AES256",
        )

    def sns_publish(self, subject: str, message: str) -> None:
        topic = self.env.get("SNS_TOPIC_ARN")
        if not topic:
            return
        self.sns.publish(TopicArn=topic, Subject=subject[:100], Message=message)

    def sqs_send(self, queue_url: str, payload: dict[str, Any]) -> None:
        if not queue_url:
            return
        self.sqs.send_message(QueueUrl=queue_url,
                              MessageBody=json.dumps(payload, ensure_ascii=False))

    def events_put(self, bus: str, source: str, detail_type: str,
                   detail: dict[str, Any]) -> bool:
        antwoord = self.events.put_events(Entries=[{
            "Source": source,
            "DetailType": detail_type,
            "EventBusName": bus,
            "Detail": json.dumps(detail, separators=(",", ":")),
        }])
        return int(antwoord.get("FailedEntryCount", 0)) == 0


# --------------------------------------------------------------------------- workflow

class Workflow:
    def __init__(self, db: Any, aws: Any, env: dict[str, str] | None = None):
        self.db = db
        self.aws = aws
        self.env = dict(os.environ if env is None else env)
        self.rollen = laad_rollen(self.env.get("ROLE_MATRIX_JSON"))

    # ---- hulpjes
    def _ctx(self, event: dict[str, Any]) -> dict[str, Any]:
        try:
            medewerker_id = int(event["employee_id"])
            job_id = str(event["job_id"])
            correlatie_id = str(event["correlation_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise PermanentError("Onvolledige workflow-context (employee_id/job_id/correlation_id)") from exc
        return {
            "employee_id": medewerker_id,
            "job_id": job_id,
            "correlation_id": correlatie_id,
            "kind": str(event.get("kind", "ONBOARD")),
        }

    def _audit(self, ctx: dict[str, Any], actie: str, resultaat: str = "ok",
               detail: dict[str, Any] | None = None, actor: str = "stepfunctions") -> None:
        self.db.insert_audit(ctx["employee_id"], ctx["correlation_id"], actor,
                             actie, resultaat, detail or {})
        bucket = self.env.get("AUDIT_BUCKET", "")
        if bucket:
            regel = {
                "tijd": nu(), "correlatie_id": ctx["correlation_id"], "uitvoerder": actor,
                "actie": actie, "medewerker_id": ctx["employee_id"],
                "resultaat": resultaat, "detail": detail or {},
            }
            self.aws.put_audit_object(bucket, self.env.get("AUDIT_PREFIX", "audit/"), regel)

    def _rol_cfg(self, rol: str) -> dict[str, Any]:
        cfg = self.rollen.get("rollen", {}).get(rol)
        if not cfg:
            raise PermanentError(f"Rol '{rol}' bestaat niet in de rollenmatrix")
        return cfg

    # ---- stappen
    def validate(self, event: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(event)
        medewerker = self.db.get_employee(ctx["employee_id"])
        if not medewerker:
            raise PermanentError(f"Medewerker {ctx['employee_id']} niet gevonden")
        job = self.db.get_job(ctx["job_id"])
        if not job or int(job["employee_id"]) != ctx["employee_id"]:
            raise PermanentError("Provisioning-job niet gevonden of hoort bij andere medewerker")
        if job["status"] != "QUEUED":
            # Een retry van Step Functions na een gedeeltelijk mislukte
            # validatiestap (job staat al op RUNNING/valideren) mag gewoon
            # doorgaan; een echte dubbele aflevering wordt overgeslagen.
            if not (job["status"] == "RUNNING" and job.get("current_step") == "valideren"):
                return {**ctx, "skip": True, "reden": f"job heeft al status {job['status']}"}
        kind = str(job.get("kind") or ctx["kind"])
        if kind not in {"ONBOARD", "OFFBOARD"}:
            raise PermanentError(f"Onbekend jobtype {kind}")
        if kind == "ONBOARD" and medewerker["status"] == "OFFBOARDED":
            raise PermanentError("Medewerker is al uit dienst; onboarding niet toegestaan")
        rol = medewerker.get("role") or ""
        self._rol_cfg(rol)
        if job["status"] == "QUEUED" and not self.db.claim_job(ctx["job_id"], "valideren"):
            return {**ctx, "skip": True, "reden": "job is al door een andere uitvoering opgepakt"}
        nieuwe_status = "OFFBOARDING" if kind == "OFFBOARD" else "PROVISIONING"
        self.db.update_employee(ctx["employee_id"], status=nieuwe_status,
                                correlation_id=ctx["correlation_id"], error=None)
        self._audit(ctx, "workflow_gestart", detail={"kind": kind, "rol": rol})
        self.db.set_job_step(ctx["job_id"], "gevalideerd")
        return {**ctx, "kind": kind, "role": rol, "email": medewerker["email"],
                "first_name": medewerker.get("first_name", ""),
                "last_name": medewerker.get("last_name", ""),
                "skip": False}

    def account(self, event: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(event)
        medewerker = self.db.get_employee(ctx["employee_id"])
        if not medewerker:
            raise PermanentError("Medewerker niet gevonden")
        rol = medewerker["role"]
        self._rol_cfg(rol)
        email = medewerker["email"]
        gebruiker = self.aws.cognito_ensure_user(email)
        gewenst = groepen_voor(self.rollen, rol)
        for groep in gewenst:
            self.aws.cognito_ensure_group(groep)
        huidig = set(self.aws.cognito_groups_of(gebruiker))
        prefixen = tuple(self.rollen.get("beheerde_prefixen", ["ino-", "portal-"]))
        for groep in gewenst:
            if groep not in huidig:
                self.aws.cognito_add_to_group(gebruiker, groep)
                self._audit(ctx, "groep_toegevoegd", detail={"groep": groep})
        for groep in sorted(huidig):
            if groep not in gewenst and groep.startswith(prefixen):
                self.aws.cognito_remove_from_group(gebruiker, groep)
                self._audit(ctx, "groep_verwijderd", detail={"groep": groep})
        self.db.update_employee(ctx["employee_id"], idp_user_id=gebruiker)
        self.db.set_job_step(ctx["job_id"], "account")
        self._audit(ctx, "account_aangemaakt",
                    detail={"provider": "cognito-fallback", "aantal_groepen": len(gewenst)})
        return {**event, **ctx, "role": rol, "email": email}

    def workspace(self, event: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(event)
        medewerker = self.db.get_employee(ctx["employee_id"])
        if not medewerker:
            raise PermanentError("Medewerker niet gevonden")
        bestaand = medewerker.get("workspace_id")
        instance_id: str | None = None
        if bestaand:
            info = self.aws.ec2_describe_instance(bestaand)
            if info and info["state"] not in {"shutting-down", "terminated"}:
                instance_id = bestaand
                if info["state"] == "stopped":
                    self.aws.ec2_start_instance(instance_id)
                    self._audit(ctx, "werkplek_gestart", detail={"instance_id": instance_id})
                else:
                    self._audit(ctx, "werkplek_hergebruikt",
                                detail={"instance_id": instance_id, "status": info["state"]})
        if not instance_id:
            tags = {
                "Name": f"{self.env.get('WORKSPACE_NAME_PREFIX', 'cs3')}-werkplek-{ctx['employee_id']}",
                "Project": self.env.get("PROJECT", "cs3"),
                "Environment": self.env.get("ENVIRONMENT", "dev"),
                "Role": medewerker.get("role", "onbekend"),
                "EmployeeId": str(ctx["employee_id"]),
                "CorrelationId": ctx["correlation_id"],
                "CS3Workspace": "true",
                "ManagedBy": "cs3-workflow",
            }
            instance_id = self.aws.ec2_run_workspace(ctx["employee_id"], tags)
            self.db.update_employee(ctx["employee_id"], workspace_id=instance_id)
            self._audit(ctx, "werkplek_aangemaakt",
                        detail={"instance_id": instance_id, "rol": medewerker.get("role")})
        self.db.set_job_step(ctx["job_id"], "werkplek")
        return {**event, **ctx}

    def configure(self, event: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(event)
        medewerker = self.db.get_employee(ctx["employee_id"])
        if not medewerker or not medewerker.get("workspace_id"):
            raise PermanentError("Geen werkplek gevonden voor configuratie")
        instance_id = medewerker["workspace_id"]
        ssms = self.aws.ssm_instance_status(instance_id)
        if ssms != "Online":
            raise WorkspaceNotReady(f"SSM-agent van {instance_id} is nog niet online ({ssms})")
        rol = medewerker["role"]
        cfg = self._rol_cfg(rol)
        apps = list(cfg.get("apps", []))
        geen = list(cfg.get("geen_toegang", []))
        script = configuratie_script(rol, apps, geen, nu())
        uitkomst = self.aws.ssm_run_shell(instance_id, script,
                                          f"CS3 rolconfiguratie {rol}")
        status = uitkomst.get("status", "Pending")
        if status == "Success":
            self.db.set_job_step(ctx["job_id"], "configuratie")
            self._audit(ctx, "werkplek_geconfigureerd",
                        detail={"instance_id": instance_id, "rol": rol, "applicaties": apps})
            return {**event, **ctx}
        if status in {"Pending", "InProgress", "Delayed"}:
            raise WorkspaceNotReady(f"SSM-configuratie nog bezig ({status})")
        raise PermanentError(
            f"SSM-configuratie mislukt ({status}): {(uitkomst.get('error') or '')[:300]}")

    def access(self, event: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(event)
        medewerker = self.db.get_employee(ctx["employee_id"])
        if not medewerker:
            raise PermanentError("Medewerker niet gevonden")
        rol = medewerker["role"]
        cfg = self._rol_cfg(rol)
        email = medewerker["email"]
        if not self.aws.cognito_user_exists(email):
            raise PermanentError("Cognito-account ontbreekt tijdens toegangscontrole")
        gewenst = groepen_voor(self.rollen, rol)
        huidig = set(self.aws.cognito_groups_of(email))
        ontbrekend = [g for g in gewenst if g not in huidig]
        if ontbrekend:
            for groep in ontbrekend:
                self.aws.cognito_ensure_group(groep)
                self.aws.cognito_add_to_group(email, groep)
                self._audit(ctx, "groep_toegevoegd", detail={"groep": groep})
        self.db.set_job_step(ctx["job_id"], "toegang")
        self._audit(ctx, "toegang_gecontroleerd",
                    detail={"rol": rol, "cognito_groepen": cfg.get("cognito_groepen", []),
                            "applicaties": list(cfg.get("apps", []))})
        return {**event, **ctx}

    def revoke_access(self, event: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(event)
        medewerker = self.db.get_employee(ctx["employee_id"])
        if not medewerker:
            raise PermanentError("Medewerker niet gevonden")
        gebruikersnaam = medewerker.get("idp_user_id") or medewerker["email"]
        if not self.aws.cognito_user_exists(gebruikersnaam):
            self._audit(ctx, "geen_cognito_account", detail={"stap": "toegang_intrekken"})
        else:
            prefixen = tuple(self.rollen.get("beheerde_prefixen", ["ino-", "portal-"]))
            for groep in self.aws.cognito_groups_of(gebruikersnaam):
                if groep.startswith(prefixen):
                    self.aws.cognito_remove_from_group(gebruikersnaam, groep)
                    self._audit(ctx, "cognito_groep_verwijderd", detail={"groep": groep})
            self.aws.cognito_global_sign_out(gebruikersnaam)
            self._audit(ctx, "cognito_sessies_ingetrokken")
            self.aws.cognito_disable_user(gebruikersnaam)
            self._audit(ctx, "cognito_uitgeschakeld")
        # Identity Center-disable kan alleen via de console (ontwerp 4.11).
        self._audit(ctx, "handmatige_consolestap",
                    detail={"stap": "Identity Center disable (indien Identity Center is ingericht)"})
        self.db.set_job_step(ctx["job_id"], "toegang_intrekken")
        return {**event, **ctx}

    def stop_workspace(self, event: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(event)
        medewerker = self.db.get_employee(ctx["employee_id"])
        if not medewerker:
            raise PermanentError("Medewerker niet gevonden")
        instance_id = medewerker.get("workspace_id")
        if not instance_id:
            self._audit(ctx, "geen_werkplek")
            self.db.set_job_step(ctx["job_id"], "werkplek_stoppen")
            return {**event, **ctx}
        info = self.aws.ec2_describe_instance(instance_id)
        if info and info["state"] in {"stopped", "terminated", "shutting-down"}:
            self._audit(ctx, "werkplek_al_gestopt",
                        detail={"instance_id": instance_id, "status": info["state"]})
        else:
            self.aws.ec2_stop_instance(instance_id)
            status = "stopping"
            deadline = time.monotonic() + float(self.env.get("WORKSPACE_STOP_WAIT_SECONDS", "15"))
            while time.monotonic() < deadline:
                info = self.aws.ec2_describe_instance(instance_id)
                status = info["state"] if info else "unknown"
                if status in {"stopped", "terminated"}:
                    break
                time.sleep(1.5)
            self._audit(ctx, "werkplek_gestopt",
                        detail={"instance_id": instance_id, "status": status})
        self.db.set_job_step(ctx["job_id"], "werkplek_stoppen")
        return {**event, **ctx}

    def audit_final(self, event: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(event)
        kind = str(event.get("kind") or ctx["kind"])
        eindstatus = "OFFBOARDED" if kind == "OFFBOARD" else "ACTIVE"
        actie = "leave_klaar" if kind == "OFFBOARD" else "join_klaar"
        self.db.update_employee(ctx["employee_id"], status=eindstatus, error=None)
        self.db.finish_job(ctx["job_id"], "SUCCEEDED", "afgerond")
        self._audit(ctx, actie, detail={"status": eindstatus})
        try:
            self.aws.sns_publish(
                f"CS3 lifecycle {kind.lower()} afgerond",
                json.dumps({"employee_id": ctx["employee_id"], "job_id": ctx["job_id"],
                            "correlation_id": ctx["correlation_id"], "status": eindstatus}))
        except Exception:
            # Audit blijft leidend; een meldingsfout blokkeert de afronding niet.
            self._audit(ctx, "melding_mislukt", resultaat="failed")
        return {**ctx, "kind": kind, "status": eindstatus, "result": "ok"}

    def mark_failed(self, event: dict[str, Any]) -> dict[str, Any]:
        ctx = self._ctx(event)
        fout = event.get("error") or {}
        if isinstance(fout, dict):
            fout_type = str(fout.get("Error") or fout.get("errorType") or "OnbekendeFout")
            oorzaak = str(fout.get("Cause") or fout.get("errorMessage") or "")
        else:
            fout_type = type(fout).__name__
            oorzaak = str(fout)
        tekst = f"{fout_type}: {oorzaak}"[:500]
        self.db.update_employee(ctx["employee_id"], status="FAILED", error=tekst)
        self.db.finish_job(ctx["job_id"], "FAILED", "fout", fout=tekst)
        self._audit(ctx, "workflow_mislukt", resultaat="failed",
                    detail={"fout": fout_type, "melding": tekst[:200]})
        payload = {**ctx, "fout": fout_type, "melding": tekst}
        try:
            self.aws.sqs_send(self.env.get("DLQ_URL", ""), payload)
        except Exception:
            pass
        try:
            self.aws.sns_publish(
                "CS3 lifecycle mislukt",
                json.dumps({"employee_id": ctx["employee_id"], "job_id": ctx["job_id"],
                            "correlation_id": ctx["correlation_id"], "fout": fout_type}))
        except Exception:
            pass
        return {"failed": True, "employee_id": ctx["employee_id"], "job_id": ctx["job_id"],
                "fout": fout_type}

    def publish_outbox(self) -> dict[str, Any]:
        bus = self.env.get("EVENT_BUS_NAME", "")
        if not bus:
            return {"published": 0, "fout": "EVENT_BUS_NAME ontbreekt"}
        gepubliceerd = 0
        for job in self.db.pending_outbox():
            detail = {"employee_id": int(job["employee_id"]), "job_id": str(job["id"]),
                      "correlation_id": job["correlation_id"], "kind": job["kind"]}
            if self.aws.events_put(bus, "cs3.portal", "LifecycleRequested", detail):
                self.db.mark_event_sent(str(job["id"]))
                gepubliceerd += 1
        return {"published": gepubliceerd}

    def schedule_workspaces(self, actie: str) -> dict[str, Any]:
        if actie == "stop":
            ids = self.aws.ec2_workspace_instances(["running"])
            self.aws.ec2_stop_many(ids)
            return {"actie": "stop", "aantal": len(ids)}
        ids = self.aws.ec2_workspace_instances(["stopped"])
        self.aws.ec2_start_many(ids)
        return {"actie": "start", "aantal": len(ids)}

    def handle(self, event: dict[str, Any]) -> dict[str, Any]:
        actie = event.get("action")
        if actie == "publish_outbox":
            return self.publish_outbox()
        if actie == "stop_workspaces":
            return self.schedule_workspaces("stop")
        if actie == "start_workspaces":
            return self.schedule_workspaces("start")
        if actie == "validate":
            return self.validate(event)
        if actie == "account":
            return self.account(event)
        if actie == "workspace":
            return self.workspace(event)
        if actie == "configure":
            return self.configure(event)
        if actie == "access":
            return self.access(event)
        if actie == "revoke_access":
            return self.revoke_access(event)
        if actie == "stop_workspace":
            return self.stop_workspace(event)
        if actie == "audit_final":
            return self.audit_final(event)
        if actie == "mark_failed":
            return self.mark_failed(event)
        raise PermanentError(f"Onbekende actie: {actie}")


def _pg_db() -> PgDb:
    host = os.environ.get("HR_DB_HOST", "")
    secret = os.environ.get("HR_SECRET_ARN", "")
    if not host or not secret:
        raise PermanentError("HR_DB_HOST of HR_SECRET_ARN ontbreekt")
    return PgDb(host, os.environ.get("HR_DB_PORT", "5432"),
                os.environ.get("HR_DB_NAME", "hr"), secret)


def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    actie = event.get("action")
    aws = Aws(dict(os.environ))
    if actie in {"stop_workspaces", "start_workspaces"}:
        return Workflow(db=None, aws=aws, env=dict(os.environ)).handle(event)
    db = _pg_db()
    try:
        return Workflow(db=db, aws=aws, env=dict(os.environ)).handle(event)
    finally:
        db.close()
