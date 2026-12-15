from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

HIER = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("cs3_handler", HIER / "lambda" / "handler.py")
handler = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules["cs3_handler"] = handler
spec.loader.exec_module(handler)


ROLLEN = {
    "basisgroep": "ino-alle-medewerkers",
    "beheerde_prefixen": ["ino-", "portal-"],
    "rollen": {
        "developer": {
            "groepen": ["ino-developers"],
            "cognito_groepen": ["portal-developer"],
            "apps": ["VS Code", "Git", "terminal"],
            "geen_toegang": ["HR-applicatie"],
        },
        "hr-medewerker": {
            "groepen": ["ino-hr"],
            "cognito_groepen": ["portal-hr"],
            "apps": ["HR-applicatie"],
            "geen_toegang": ["ontwikkeltools"],
        },
        "it-beheerder": {
            "groepen": ["ino-platform-admins"],
            "cognito_groepen": ["portal-beheerder"],
            "apps": ["beheertools"],
            "geen_toegang": ["salarisdata"],
        },
        "auditor": {
            "groepen": ["ino-auditors"],
            "cognito_groepen": ["portal-auditor"],
            "apps": ["auditdashboard"],
            "geen_toegang": ["werkplek"],
        },
    },
}


class InMemoryDb:
    def __init__(self, rol: str = "developer"):
        self.employees = {1004: {
            "id": 1004, "email": "daan.bakker@innovatech.example",
            "first_name": "Daan", "last_name": "Bakker", "department": "Development",
            "role": rol, "status": "PENDING", "idp_user_id": None,
            "workspace_id": None, "correlation_id": None, "error": None,
        }}
        self.jobs = {"job-1": {
            "id": "job-1", "employee_id": 1004, "kind": "ONBOARD",
            "status": "QUEUED", "current_step": None, "attempts": 0,
            "correlation_id": "corr-1", "event_sent": False,
        }}
        self.audit: list[dict] = []

    def get_employee(self, mid):
        rij = self.employees.get(int(mid))
        return dict(rij) if rij else None

    def get_job(self, job_id):
        rij = self.jobs.get(job_id)
        return dict(rij) if rij else None

    def claim_job(self, job_id, stap):
        job = self.jobs.get(job_id)
        if job and job["status"] == "QUEUED":
            job["status"] = "RUNNING"
            job["current_step"] = stap
            job["attempts"] += 1
            return True
        return False

    def set_job_step(self, job_id, stap):
        if job_id in self.jobs:
            self.jobs[job_id]["current_step"] = stap

    def finish_job(self, job_id, status, stap, fout=None):
        job = self.jobs.get(job_id)
        if job:
            job["status"] = status
            job["current_step"] = stap
            job["last_error"] = fout

    def update_employee(self, mid, **velden):
        self.employees[int(mid)].update(velden)

    def insert_audit(self, medewerker_id, correlatie_id, actor, actie, resultaat, detail=None):
        self.audit.append({"medewerker_id": medewerker_id, "correlatie_id": correlatie_id,
                           "actor": actor, "actie": actie, "resultaat": resultaat,
                           "detail": detail or {}})

    def pending_outbox(self):
        return [dict(j) for j in self.jobs.values()
                if j["status"] == "QUEUED" and not j["event_sent"]]

    def mark_event_sent(self, job_id):
        self.jobs[job_id]["event_sent"] = True


class FakeAws:
    def __init__(self):
        self.users: dict[str, set[str]] = {}
        self.groups_created: set[str] = set()
        self.disabled: set[str] = set()
        self.signed_out: list[str] = []
        self.instances: dict[str, dict] = {}
        self.run_calls: list[dict] = []
        self.ssm_calls: list[dict] = []
        self.ssm_status = "Online"
        self.ssm_result = {"status": "Success", "output": "ok", "error": ""}
        self.audit_objects: list[dict] = []
        self.sns: list[dict] = []
        self.sqs: list[dict] = []
        self.events: list[dict] = []

    # Cognito
    def cognito_user_exists(self, username):
        return username in self.users

    def cognito_ensure_user(self, email):
        self.users.setdefault(email, set())
        self.disabled.discard(email)
        return email

    def cognito_ensure_group(self, groep):
        self.groups_created.add(groep)

    def cognito_groups_of(self, username):
        return sorted(self.users.get(username, set()))

    def cognito_add_to_group(self, username, groep):
        self.users.setdefault(username, set()).add(groep)

    def cognito_remove_from_group(self, username, groep):
        self.users.setdefault(username, set()).discard(groep)

    def cognito_global_sign_out(self, username):
        self.signed_out.append(username)

    def cognito_disable_user(self, username):
        self.disabled.add(username)

    # EC2
    def ec2_run_workspace(self, mid, tags):
        iid = "i-workspace-1"
        self.instances[iid] = {"id": iid, "state": "running", "tags": tags}
        self.run_calls.append({"mid": mid, "tags": tags})
        return iid

    def ec2_describe_instance(self, iid):
        return self.instances.get(iid)

    def ec2_start_instance(self, iid):
        self.instances[iid]["state"] = "running"

    def ec2_stop_instance(self, iid):
        self.instances[iid]["state"] = "stopped"
        return self.instances[iid]

    def ec2_workspace_instances(self, states):
        return [i for i, v in self.instances.items() if v["state"] in states and v["tags"].get("CS3Workspace") == "true"]

    def ec2_stop_many(self, ids):
        for iid in ids:
            self.instances[iid]["state"] = "stopped"

    def ec2_start_many(self, ids):
        for iid in ids:
            self.instances[iid]["state"] = "running"

    # SSM
    def ssm_instance_status(self, iid):
        return self.ssm_status

    def ssm_run_shell(self, iid, script, comment):
        self.ssm_calls.append({"instance_id": iid, "script": script, "comment": comment})
        return dict(self.ssm_result)

    # overig
    def put_audit_object(self, bucket, prefix, regel):
        self.audit_objects.append({"bucket": bucket, "prefix": prefix, "regel": regel})

    def sns_publish(self, subject, message):
        self.sns.append({"subject": subject, "message": message})

    def sqs_send(self, queue_url, payload):
        self.sqs.append({"queue": queue_url, "payload": payload})

    def events_put(self, bus, source, detail_type, detail):
        self.events.append({"bus": bus, "source": source, "detail_type": detail_type, "detail": detail})
        return True


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.db = InMemoryDb()
        self.aws = FakeAws()
        self.env = {
            "ROLE_MATRIX_JSON": json.dumps(ROLLEN),
            "AUDIT_BUCKET": "audit-test",
            "EVENT_BUS_NAME": "cs3-bus",
            "DLQ_URL": "https://sqs.example/dlq",
            "SNS_TOPIC_ARN": "arn:aws:sns:eu-central-1:1:alerts",
            "WORKSPACE_AMI_ID": "ami-123",
            "WORKSPACE_SUBNET_ID": "subnet-1",
            "WORKSPACE_SECURITY_GROUP_ID": "sg-1",
            "WORKSPACE_INSTANCE_PROFILE": "profile-1",
        }
        self.workflow = handler.Workflow(self.db, self.aws, self.env)

    def test_volledige_onboarding_flow(self):
        ctx = {"employee_id": 1004, "job_id": "job-1", "correlation_id": "corr-1",
               "kind": "ONBOARD"}
        uitkomst = self.workflow.handle({**ctx, "action": "validate"})
        self.assertFalse(uitkomst["skip"])
        self.assertEqual(self.db.employees[1004]["status"], "PROVISIONING")
        for actie in ("account", "workspace", "configure", "access", "audit_final"):
            uitkomst = self.workflow.handle({**ctx, "action": actie, "role": "developer"})
        self.assertEqual(self.db.employees[1004]["status"], "ACTIVE")
        self.assertEqual(self.db.jobs["job-1"]["status"], "SUCCEEDED")
        self.assertEqual(self.db.employees[1004]["idp_user_id"], "daan.bakker@innovatech.example")
        self.assertEqual(self.aws.instances["i-workspace-1"]["tags"]["CS3Workspace"], "true")
        self.assertEqual(self.aws.instances["i-workspace-1"]["tags"]["Role"], "developer")
        groepen = self.aws.users["daan.bakker@innovatech.example"]
        self.assertIn("portal-developer", groepen)
        self.assertIn("ino-developers", groepen)
        self.assertIn("ino-alle-medewerkers", groepen)
        script = self.aws.ssm_calls[0]["script"]
        self.assertIn("VS Code", script)
        self.assertIn("HR-applicatie", script)  # in de deny-list
        acties = [a["actie"] for a in self.db.audit]
        for verwacht in ("workflow_gestart", "account_aangemaakt", "werkplek_aangemaakt",
                         "werkplek_geconfigureerd", "toegang_gecontroleerd", "join_klaar"):
            self.assertIn(verwacht, acties)
        self.assertTrue(self.aws.audit_objects)
        self.assertEqual(len(self.aws.sns), 1)

    def test_retry_na_geclaimde_validatie_gaat_door(self):
        self.db.jobs["job-1"]["status"] = "RUNNING"
        self.db.jobs["job-1"]["current_step"] = "valideren"
        self.db.employees[1004]["status"] = "PROVISIONING"
        uitkomst = self.workflow.handle({
            "action": "validate", "employee_id": 1004, "job_id": "job-1",
            "correlation_id": "corr-1", "kind": "ONBOARD",
        })
        self.assertFalse(uitkomst["skip"])
        self.assertEqual(self.db.employees[1004]["status"], "PROVISIONING")
        self.assertIn("workflow_gestart", [a["actie"] for a in self.db.audit])

    def test_dubbele_aflevering_doet_niets(self):
        ctx = {"employee_id": 1004, "job_id": "job-1", "correlation_id": "corr-1",
               "kind": "ONBOARD", "action": "validate"}
        eerste = self.workflow.handle(ctx)
        tweede = self.workflow.handle(ctx)
        self.assertFalse(eerste["skip"])
        self.assertTrue(tweede["skip"])
        self.assertEqual(self.db.jobs["job-1"]["attempts"], 1)

    def test_offboarding_trekt_toegang_in_en_stopt_werkplek(self):
        self.db.employees[1004]["status"] = "ACTIVE"
        self.db.employees[1004]["idp_user_id"] = "daan.bakker@innovatech.example"
        self.db.employees[1004]["workspace_id"] = "i-workspace-1"
        self.aws.users["daan.bakker@innovatech.example"] = {"portal-developer", "ino-developers",
                                                            "ino-alle-medewerkers", "andere-groep"}
        self.aws.instances["i-workspace-1"] = {
            "id": "i-workspace-1", "state": "running",
            "tags": {"CS3Workspace": "true"},
        }
        self.db.jobs["job-1"]["kind"] = "OFFBOARD"
        ctx = {"employee_id": 1004, "job_id": "job-1", "correlation_id": "corr-1",
               "kind": "OFFBOARD"}
        self.workflow.handle({**ctx, "action": "validate"})
        self.assertEqual(self.db.employees[1004]["status"], "OFFBOARDING")
        for actie in ("revoke_access", "stop_workspace", "audit_final"):
            self.workflow.handle({**ctx, "action": actie})
        self.assertEqual(self.db.employees[1004]["status"], "OFFBOARDED")
        self.assertEqual(self.db.jobs["job-1"]["status"], "SUCCEEDED")
        self.assertIn("daan.bakker@innovatech.example", self.aws.disabled)
        self.assertIn("daan.bakker@innovatech.example", self.aws.signed_out)
        self.assertEqual(self.aws.users["daan.bakker@innovatech.example"], {"andere-groep"})
        self.assertEqual(self.aws.instances["i-workspace-1"]["state"], "stopped")
        acties = [a["actie"] for a in self.db.audit]
        self.assertIn("cognito_sessies_ingetrokken", acties)
        self.assertIn("werkplek_gestopt", acties)
        self.assertIn("leave_klaar", acties)

    def test_mark_failed_schrijft_audit_dlq_en_status(self):
        ctx = {"employee_id": 1004, "job_id": "job-1", "correlation_id": "corr-1",
               "kind": "ONBOARD", "action": "mark_failed",
               "error": {"Error": "WorkspaceNotReady", "Cause": "SSM offline"}}
        uitkomst = self.workflow.handle(ctx)
        self.assertTrue(uitkomst["failed"])
        self.assertEqual(self.db.employees[1004]["status"], "FAILED")
        self.assertEqual(self.db.jobs["job-1"]["status"], "FAILED")
        self.assertIn("WorkspaceNotReady", self.db.jobs["job-1"]["last_error"])
        self.assertEqual(len(self.aws.sqs), 1)
        self.assertEqual(self.aws.sqs[0]["payload"]["job_id"], "job-1")
        self.assertEqual(self.db.audit[-1]["resultaat"], "failed")

    def test_configuratie_wacht_als_ssm_nog_niet_online_is(self):
        self.workflow.handle({"action": "validate", "employee_id": 1004, "job_id": "job-1",
                              "correlation_id": "corr-1", "kind": "ONBOARD"})
        self.workflow.handle({"action": "workspace", "employee_id": 1004, "job_id": "job-1",
                              "correlation_id": "corr-1", "kind": "ONBOARD"})
        self.aws.ssm_status = "ConnectionLost"
        with self.assertRaises(handler.WorkspaceNotReady):
            self.workflow.handle({"action": "configure", "employee_id": 1004, "job_id": "job-1",
                                  "correlation_id": "corr-1", "kind": "ONBOARD"})

    def test_publish_outbox_en_idempotent_markeren(self):
        self.db.jobs["job-1"]["created_at"] = "oud"
        uitkomst = self.workflow.handle({"action": "publish_outbox"})
        self.assertEqual(uitkomst["published"], 1)
        self.assertTrue(self.db.jobs["job-1"]["event_sent"])
        self.assertEqual(self.aws.events[0]["detail"]["employee_id"], 1004)
        self.assertEqual(self.aws.events[0]["detail_type"], "LifecycleRequested")

    def test_audit_en_logs_bevatten_geen_pii(self):
        ctx = {"employee_id": 1004, "job_id": "job-1", "correlation_id": "corr-1",
               "kind": "ONBOARD", "action": "validate"}
        self.workflow.handle(ctx)
        self.workflow.handle({**ctx, "action": "account", "role": "developer"})
        tekst = json.dumps(self.db.audit, ensure_ascii=False) + json.dumps(
            [o["regel"] for o in self.aws.audit_objects], ensure_ascii=False)
        self.assertNotIn("Daan", tekst)
        self.assertNotIn("Bakker", tekst)
        self.assertNotIn("daan.bakker@innovatech.example", tekst)
        self.assertNotIn("Daan", json.dumps(self.aws.sns))
        self.assertNotIn("daan.bakker@", json.dumps(self.aws.sqs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
