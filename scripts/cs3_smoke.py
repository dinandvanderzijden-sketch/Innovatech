#!/usr/bin/env python3
"""End-to-end smoke test voor T-01 (onboarding) en T-02 (offboarding).

Draait in de Deploy-workflow nadat Terraform en het portaal zijn uitgerold.
Maakt via de RDS Data API een fictieve medewerker + onboarding-job aan, publiceert
een EventBridge-event (zoals het portaal doet), wacht op de Step Functions-
workflow en controleert status, Cognito, werkplek en audit. Daarna volgt de
offboarding en wordt de testdata opgeruimd. Het bewijs wordt als JSON in de
artifacts-bucket gezet en samengevat in de GitHub step summary.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
import uuid

import boto3
from botocore.exceptions import ClientError

REGIO = os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "eu-central-1"))
CLUSTER_ARN = os.environ["HR_CLUSTER_ARN"]
SECRET_ARN = os.environ["HR_SECRET_ARN"]
STATE_MACHINE_ARN = os.environ["STATE_MACHINE_ARN"]
EVENT_BUS_NAME = os.environ["EVENT_BUS_NAME"]
ARTIFACTS_BUCKET = os.environ.get("ARTIFACTS_BUCKET", "")

rds = boto3.client("rds-data", region_name=REGIO)
events = boto3.client("events", region_name=REGIO)
ec2 = boto3.client("ec2", region_name=REGIO)
cognito = boto3.client("cognito-idp", region_name=REGIO)
sfn = boto3.client("stepfunctions", region_name=REGIO)
s3 = boto3.client("s3", region_name=REGIO)


def log(bericht: str) -> None:
    print(f"[{dt.datetime.now(dt.timezone.utc):%H:%M:%S}] {bericht}", flush=True)


def _param(naam: str, waarde) -> dict:
    if waarde is None:
        return {"name": naam, "value": {"isNull": True}}
    if isinstance(waarde, bool):
        return {"name": naam, "value": {"booleanValue": waarde}}
    if isinstance(waarde, int):
        return {"name": naam, "value": {"longValue": waarde}}
    return {"name": naam, "value": {"stringValue": str(waarde)}}


def sql(query: str, params: dict | None = None) -> tuple[list[dict], int]:
    kwargs = {
        "resourceArn": CLUSTER_ARN, "secretArn": SECRET_ARN, "database": "hr",
        "sql": query, "includeResultMetadata": True, "formatRecordsAs": "JSON",
    }
    if params:
        kwargs["parameters"] = [_param(k, v) for k, v in params.items()]
    antwoord = rds.execute_statement(**kwargs)
    ruw = antwoord.get("formattedRecords")
    rijen = json.loads(ruw) if ruw else []
    return rijen, int(antwoord.get("numberOfRecordsUpdated", 0))


def wacht_op_schema(timeout: int = 240) -> None:
    deadline = time.monotonic() + timeout
    laatste = ""
    while time.monotonic() < deadline:
        try:
            rijen, _ = sql("SELECT to_regclass('public.employees') AS tabel")
            if rijen and rijen[0].get("tabel"):
                return
        except ClientError as exc:
            laatste = str(exc)
        time.sleep(5)
    raise RuntimeError(f"Portaal-database/tabellen niet binnen {timeout}s gereed: {laatste}")


def rol_id(rol: str, timeout: int = 60) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rijen, _ = sql("SELECT id::text AS id FROM roles WHERE name = :rol", {"rol": rol})
        if rijen:
            return rijen[0]["id"]
        time.sleep(2)
    raise RuntimeError(f"Rol {rol} niet gevonden in de rollen-tabel")


def maak_medewerker(rol: str, email: str, voornaam: str = "Smoke", achternaam: str = "Test") -> int:
    role_id = rol_id(rol)
    rijen, _ = sql(
        """INSERT INTO employees
               (first_name, last_name, email, department, role_id, status, start_date,
                created_by, created_at, updated_at)
           VALUES (:first_name, :last_name, :email, 'Development', CAST(:role_id AS uuid),
                   'PENDING', '2027-01-04', 'smoke-test', now(), now())
           RETURNING id""",
        {"first_name": voornaam, "last_name": achternaam, "email": email, "role_id": role_id},
    )
    return int(rijen[0]["id"])


def maak_job(medewerker_id: int, kind: str) -> tuple[str, str]:
    job_id = str(uuid.uuid4())
    correlatie = uuid.uuid4().hex
    sql(
        """INSERT INTO provisioning_jobs
               (id, employee_id, kind, status, attempts, correlation_id, event_sent, created_at)
           VALUES (CAST(:id AS uuid), :employee_id, :kind, 'QUEUED', 0, :correlatie, false, now())""",
        {"id": job_id, "employee_id": medewerker_id, "kind": kind, "correlatie": correlatie},
    )
    events.put_events(Entries=[{
        "Source": "cs3.portal", "DetailType": "LifecycleRequested",
        "EventBusName": EVENT_BUS_NAME,
        "Detail": json.dumps({"employee_id": medewerker_id, "job_id": job_id,
                              "correlation_id": correlatie, "kind": kind}),
    }])
    return job_id, correlatie


def haal_status(medewerker_id: int, job_id: str) -> dict:
    rijen, _ = sql(
        """SELECT e.status, e.workspace_id, e.idp_user_id,
                  j.status AS job_status, j.current_step, j.last_error, j.attempts
           FROM employees e JOIN provisioning_jobs j ON j.employee_id = e.id
           WHERE e.id = :employee_id AND j.id = CAST(:job_id AS uuid)""",
        {"employee_id": medewerker_id, "job_id": job_id},
    )
    if not rijen:
        raise RuntimeError("Medewerker/job niet gevonden")
    return rijen[0]


def wacht_op_status(medewerker_id: int, job_id: str, eindstatus: str, timeout: int = 660) -> dict:
    deadline = time.monotonic() + timeout
    laatste_melding = None
    while time.monotonic() < deadline:
        rij = haal_status(medewerker_id, job_id)
        melding = f"status={rij['status']} job={rij['job_status']} stap={rij.get('current_step')}"
        if melding != laatste_melding:
            log(melding)
            laatste_melding = melding
        if rij["status"] in {eindstatus, "FAILED"} or rij["job_status"] in {"FAILED", "SUCCEEDED"}:
            return rij
        time.sleep(8)
    raise RuntimeError(f"Timeout na {timeout}s; laatste status: {laatste_melding}")


def audit_regels(medewerker_id: int) -> list[dict]:
    rijen, _ = sql(
        """SELECT actor, action, result, occurred_at::text AS tijd, correlation_id,
                  COALESCE(after::text, '{}') AS detail
           FROM audit_events WHERE entity_id = :entity_id ORDER BY id""",
        {"entity_id": str(medewerker_id)},
    )
    return rijen


def laatste_executies(aantal: int = 5) -> list[dict]:
    antwoord = sfn.list_executions(stateMachineArn=STATE_MACHINE_ARN, maxResults=aantal)
    return [{"name": e["name"], "status": e["status"], "startDate": e["startDate"].isoformat(),
             "stopDate": e["stopDate"].isoformat() if e.get("stopDate") else None}
            for e in antwoord.get("executions", [])]


def cognito_gebruiker(email: str) -> dict | None:
    pool = os.environ.get("COGNITO_POOL_ID", "")
    if not pool:
        return None
    try:
        return cognito.admin_get_user(UserPoolId=pool, Username=email)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "UserNotFoundException":
            return None
        raise


def werkplek_state(instance_id: str) -> str | None:
    if not instance_id:
        return None
    try:
        res = ec2.describe_instances(InstanceIds=[instance_id])
    except ClientError:
        return None
    for reservering in res.get("Reservations", []):
        for inst in reservering.get("Instances", []):
            return inst["State"]["Name"]
    return None


def ruim_op(medewerker_id: int, email: str, instance_id: str | None,
            pool_id: str) -> None:
    try:
        if instance_id:
            try:
                ec2.terminate_instances(InstanceIds=[instance_id])
                log(f"Werkplek {instance_id} beëindigd (testopruiming)")
            except ClientError as exc:
                log(f"Werkplek beëindigen overgeslagen: {exc}")
        if pool_id:
            try:
                cognito.admin_delete_user(UserPoolId=pool_id, Username=email)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "UserNotFoundException":
                    log(f"Cognito-gebruiker verwijderen overgeslagen: {exc}")
        sql("DELETE FROM provisioning_jobs WHERE employee_id = :id", {"id": medewerker_id})
        sql("DELETE FROM employees WHERE id = :id", {"id": medewerker_id})
        log("Testmedewerker en -jobs opgeruimd")
    except Exception as exc:  # noqa: BLE001
        log(f"Opruimen gaf een fout (niet fataal): {exc}")


def schrijf_evidence(evidence: dict) -> None:
    tekst = json.dumps(evidence, indent=2, ensure_ascii=False, default=str)
    if ARTIFACTS_BUCKET:
        sleutel = f"reports/cs3-smoke/smoke-{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}.json"
        try:
            s3.put_object(Bucket=ARTIFACTS_BUCKET, Key=sleutel,
                          Body=tekst.encode("utf-8"), ContentType="application/json",
                          ServerSideEncryption="AES256")
            evidence["_bewijs_sleutel"] = f"s3://{ARTIFACTS_BUCKET}/{sleutel}"
            log(f"Bewijs opgeslagen: s3://{ARTIFACTS_BUCKET}/{sleutel}")
        except Exception as exc:  # noqa: BLE001
            log(f"Bewijs naar S3 mislukt: {exc}")
    samenvatting = os.environ.get("GITHUB_STEP_SUMMARY")
    if samenvatting:
        with open(samenvatting, "a", encoding="utf-8") as f:
            f.write("### CS3 end-to-end smoke (T-01/T-02)\n\n")
            f.write(f"- Onboarding: **{evidence.get('resultaat', 'onbekend')}**\n")
            f.write(f"- Medewerker-ID: {evidence.get('employee_id')}\n")
            f.write(f"- Werkplek: {evidence.get('workspace_id', '—')} "
                    f"(eindstatus {evidence.get('werkplek_na_offboarding', '—')})\n")
            f.write(f"- Cognito uitgeschakeld na offboarding: "
                    f"{evidence.get('cognito_uitgeschakeld', '—')}\n")
            if evidence.get("_bewijs_sleutel"):
                f.write(f"- Bewijs: `{evidence['_bewijs_sleutel']}`\n")
            if evidence.get("fout"):
                f.write(f"- Fout: `{evidence['fout']}`\n")
            f.write("\n")


def main() -> int:
    pool_id = os.environ.get("COGNITO_POOL_ID", "")
    evidence: dict = {"test": "T-01/T-02", "gestart": dt.datetime.now(dt.timezone.utc).isoformat(),
                      "regio": REGIO}
    medewerker_id: int | None = None
    email = f"smoke.{uuid.uuid4().hex[:10]}@innovatech.example"
    instance_id: str | None = None
    try:
        log("Wachten tot het portaal de HR-tabellen heeft aangemaakt...")
        wacht_op_schema()
        medewerker_id = maak_medewerker("developer", email)
        evidence["employee_id"] = medewerker_id
        log(f"Testmedewerker {medewerker_id} aangemaakt; onboarding starten")

        onboarding_job, onboarding_corr = maak_job(medewerker_id, "ONBOARD")
        evidence["onboarding_job_id"] = onboarding_job
        status = wacht_op_status(medewerker_id, onboarding_job, "ACTIVE")
        instance_id = status.get("workspace_id")
        evidence["onboarding"] = status
        evidence["workspace_id"] = instance_id
        if status["status"] != "ACTIVE":
            raise RuntimeError(f"Onboarding mislukt: status={status['status']} "
                               f"fout={status.get('last_error')}")
        user = cognito_gebruiker(email)
        if not user or not user.get("Enabled", False):
            raise RuntimeError("Cognito-account ontbreekt of is niet actief na onboarding")
        if not instance_id:
            raise RuntimeError("Geen werkplek-ID na onboarding")
        evidence["werkplek_state_na_onboarding"] = werkplek_state(instance_id)
        acties = [r["action"] for r in audit_regels(medewerker_id)]
        vereist_onboard = ["workflow_gestart", "account_aangemaakt", "werkplek_aangemaakt",
                           "werkplek_geconfigureerd", "toegang_gecontroleerd", "join_klaar"]
        ontbreekt = [a for a in vereist_onboard if a not in acties]
        if ontbreekt:
            raise RuntimeError(f"Audit mist stappen tijdens onboarding: {ontbreekt}")
        evidence["audit_onboarding"] = acties

        log("Onboarding geslaagd; offboarding starten")
        offboard_job, offboard_corr = maak_job(medewerker_id, "OFFBOARD")
        evidence["offboarding_job_id"] = offboard_job
        status_uit = wacht_op_status(medewerker_id, offboard_job, "OFFBOARDED")
        evidence["offboarding"] = status_uit
        if status_uit["status"] != "OFFBOARDED":
            raise RuntimeError(f"Offboarding mislukt: status={status_uit['status']} "
                               f"fout={status_uit.get('last_error')}")
        user_na = cognito_gebruiker(email)
        evidence["cognito_uitgeschakeld"] = bool(user_na) and not user_na.get("Enabled", True)
        if not evidence["cognito_uitgeschakeld"]:
            raise RuntimeError("Cognito-account is na offboarding nog actief")
        deadline = time.monotonic() + 60
        state = werkplek_state(instance_id)
        while time.monotonic() < deadline and state not in {"stopped", "terminated"}:
            time.sleep(4)
            state = werkplek_state(instance_id)
        evidence["werkplek_na_offboarding"] = state
        if state not in {"stopped", "terminated"}:
            raise RuntimeError(f"Werkplek is niet gestopt na offboarding (state={state})")

        acties_uit = [r["action"] for r in audit_regels(medewerker_id)]
        vereist_offboard = ["workflow_gestart", "cognito_sessies_ingetrokken",
                            "cognito_uitgeschakeld", "werkplek_gestopt", "leave_klaar"]
        ontbreekt_uit = [a for a in vereist_offboard if a not in acties_uit]
        if ontbreekt_uit:
            raise RuntimeError(f"Audit mist stappen tijdens offboarding: {ontbreekt_uit}")
        evidence["audit_offboarding"] = acties_uit

        alle_audit = audit_regels(medewerker_id)
        for regel in alle_audit:
            if not regel.get("actor") or not regel.get("tijd") or not regel.get("result"):
                raise RuntimeError("Auditregel mist actor, tijd of resultaat")
        audit_tekst = json.dumps(alle_audit, ensure_ascii=False)
        if email in audit_tekst or "Smoke Test" in audit_tekst:
            raise RuntimeError("Er staat PII in de auditregels")
        evidence["audit_regels_aantal"] = len(alle_audit)
        evidence["executies"] = laatste_executies()
        evidence["resultaat"] = "geslaagd"
        log("T-01 en T-02 geslaagd")
        return_code = 0
    except Exception as exc:  # noqa: BLE001
        evidence["resultaat"] = "mislukt"
        evidence["fout"] = str(exc)
        log(f"Smoke test mislukt: {exc}")
        if medewerker_id is not None:
            try:
                evidence["audit_bij_fout"] = audit_regels(medewerker_id)
            except Exception:
                pass
        return_code = 1
    finally:
        if medewerker_id is not None:
            ruim_op(medewerker_id, email, instance_id, pool_id)
        schrijf_evidence(evidence)
    return return_code


if __name__ == "__main__":
    raise SystemExit(main())
