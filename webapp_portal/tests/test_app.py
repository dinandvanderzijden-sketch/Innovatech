from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HIER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HIER))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import Employee, ImportBatch, ProvisioningJob, create_app  # noqa: E402


class PortaalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "test.db"
        self.env = patch.dict(os.environ, {"DEV_ROLE": "hr", "DEV_USER": "hr@test"})
        self.env.start()
        self.app = create_app(database_url=f"sqlite:///{self.db}", seed_demo=True, dev_auth=True)
        self.app.config["CSRF_ENABLED"] = False
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        self.app.extensions["engine"].dispose()
        self.env.stop()
        self.tmp.cleanup()

    def sessie(self) -> Session:
        return Session(self.app.extensions["engine"])

    def test_health_werkt_zonder_login(self) -> None:
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.client.get("/healthz").data, b"ok\n")

    def test_dashboard_toont_demo(self) -> None:
        antwoord = self.client.get("/")
        self.assertEqual(antwoord.status_code, 200)
        self.assertIn(b"Dashboard", antwoord.data)
        self.assertIn(b"Sanne", antwoord.data)

    def test_hr_maakt_medewerker_aan(self) -> None:
        antwoord = self.client.post("/employees", data={
            "voornaam": "Nieuwe", "achternaam": "Medewerker",
            "email": "nieuwe.medewerker@innovatech.example",
            "afdeling": "Development", "rol": "developer",
            "startdatum": "2027-01-04",
        }, follow_redirects=True)
        self.assertEqual(antwoord.status_code, 200)
        with self.sessie() as sessie:
            m = sessie.scalar(select(Employee).where(Employee.email == "nieuwe.medewerker@innovatech.example"))
            self.assertIsNotNone(m)
            self.assertEqual(m.status, "PENDING")
            self.assertTrue(m.correlatie_id)

    def test_employee_mag_geen_medewerker_aanmaken(self) -> None:
        with patch.dict(os.environ, {"DEV_ROLE": "employee"}):
            antwoord = self.client.post("/employees", data={
                "voornaam": "Geen", "achternaam": "Rechten",
                "email": "geen.rechten@innovatech.example",
                "afdeling": "Sales", "rol": "developer",
            })
        self.assertEqual(antwoord.status_code, 403)

    def test_api_maakt_en_toont_medewerker(self) -> None:
        antwoord = self.client.post("/api/v1/employees", json={
            "voornaam": "Api", "achternaam": "Gebruiker",
            "email": "api.gebruiker@innovatech.example",
            "afdeling": "IT", "rol": "it-beheerder",
        })
        self.assertEqual(antwoord.status_code, 202)
        data = antwoord.get_json()
        self.assertEqual(data["employee"]["status"], "PENDING")
        self.assertTrue(data["job_id"])

        lijst = self.client.get("/api/v1/employees")
        self.assertEqual(lijst.status_code, 200)
        self.assertTrue(any(m["email"] == "api.gebruiker@innovatech.example" for m in lijst.get_json()))

    def test_offboard_en_retry(self) -> None:
        with self.sessie() as sessie:
            m = sessie.scalar(select(Employee).where(Employee.email == "daan.bakker@innovatech.example"))
            mid = m.id

        antwoord = self.client.post(f"/employees/{mid}/offboard",
                                    data={"einddatum": "2026-12-31"}, follow_redirects=True)
        self.assertEqual(antwoord.status_code, 200)
        with self.sessie() as sessie:
            self.assertEqual(sessie.get(Employee, mid).status, "OFFBOARDING")

        with self.sessie() as sessie:
            m = sessie.get(Employee, mid)
            m.status = "FAILED"
            sessie.commit()
        with patch.dict(os.environ, {"DEV_ROLE": "it"}):
            antwoord = self.client.post(f"/employees/{mid}/retry", follow_redirects=True)
        self.assertEqual(antwoord.status_code, 200)
        with self.sessie() as sessie:
            self.assertEqual(sessie.get(Employee, mid).status, "PENDING")

    def test_csrf_verplicht_bij_post(self) -> None:
        app = create_app(database_url=f"sqlite:///{self.db}", seed_demo=False, dev_auth=True)
        app.config["CSRF_ENABLED"] = True
        client = app.test_client()
        antwoord = client.post("/employees", data={
            "voornaam": "Zonder", "achternaam": "Token",
            "email": "zonder.token@innovatech.example",
            "afdeling": "IT", "rol": "developer",
        })
        self.assertEqual(antwoord.status_code, 400)
        app.extensions["engine"].dispose()

    def test_api_health_en_rollen(self) -> None:
        self.assertEqual(self.client.get("/api/v1/health").get_json()["status"], "ok")
        self.assertEqual(self.client.get("/api/v1/roles").status_code, 200)

    def test_onboarding_maakt_outbox_job(self) -> None:
        antwoord = self.client.post("/api/v1/employees", json={
            "voornaam": "Job", "achternaam": "Test",
            "email": "job.test@innovatech.example",
            "afdeling": "IT", "rol": "developer",
        })
        self.assertEqual(antwoord.status_code, 202)
        job_id = antwoord.get_json()["job_id"]
        with self.sessie() as sessie:
            job = sessie.get(ProvisioningJob, __import__("uuid").UUID(job_id))
            self.assertIsNotNone(job)
            self.assertEqual(job.kind, "ONBOARD")
            self.assertEqual(job.status, "QUEUED")
            self.assertFalse(job.event_sent)

    def test_import_api_vereist_token(self) -> None:
        self.app.config["IMPORT_API_TOKEN"] = "geheim"
        antwoord = self.client.post("/api/v1/import/employees", json={
            "batch_id": "batch-1", "employees": [],
        })
        self.assertEqual(antwoord.status_code, 401)

    def test_import_api_is_idempotent_op_batch_id_en_email(self) -> None:
        self.app.config["IMPORT_API_TOKEN"] = "geheim"
        payload = {
            "batch_id": "batch-2026-12-15",
            "source": "onprem-hr",
            "employees": [{
                "voornaam": "Onprem", "achternaam": "Medewerker",
                "email": "onprem.medewerker@innovatech.example",
                "afdeling": "Finance", "rol": "hr-medewerker",
                "startdatum": "2027-01-04",
            }],
        }
        eerste = self.client.post("/api/v1/import/employees", json=payload,
                                  headers={"X-Import-Token": "geheim"})
        self.assertEqual(eerste.status_code, 202)
        data = eerste.get_json()
        self.assertEqual(data["resultaat"]["aantal_geimporteerd"], 1)
        self.assertEqual(len(data["job_ids"]), 1)

        tweede = self.client.post("/api/v1/import/employees", json=payload,
                                  headers={"X-Import-Token": "geheim"})
        self.assertEqual(tweede.status_code, 200)
        self.assertTrue(tweede.get_json()["idempotent"])

        with self.sessie() as sessie:
            medewerkers = sessie.scalars(select(Employee).where(
                Employee.email == "onprem.medewerker@innovatech.example")).all()
            self.assertEqual(len(medewerkers), 1)
            self.assertEqual(sessie.scalars(select(ImportBatch)).all()[0].batch_id,
                             "batch-2026-12-15")
        status = self.client.get("/api/v1/import/batches/batch-2026-12-15",
                                 headers={"X-Import-Token": "geheim"})
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.get_json()["imported_count"], 1)

    def test_import_api_slaat_bestaande_email_over(self) -> None:
        self.app.config["IMPORT_API_TOKEN"] = "geheim"
        antwoord = self.client.post("/api/v1/import/employees", json={
            "batch_id": "batch-dubbel",
            "employees": [{
                "voornaam": "Daan", "achternaam": "Bakker",
                "email": "daan.bakker@innovatech.example",
                "afdeling": "Development", "rol": "developer",
            }],
        }, headers={"X-Import-Token": "geheim"})
        self.assertEqual(antwoord.status_code, 202)
        self.assertEqual(antwoord.get_json()["resultaat"]["aantal_geimporteerd"], 0)
        self.assertEqual(antwoord.get_json()["resultaat"]["aantal_overgeslagen"], 1)


class AuthTest(unittest.TestCase):
    def test_zonder_alb_header_geen_toegang(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(database_url=f"sqlite:///{Path(tmp) / 'x.db'}",
                             seed_demo=False, dev_auth=False)
            client = app.test_client()
            self.assertEqual(client.get("/healthz").status_code, 200)
            self.assertEqual(client.get("/").status_code, 302)
            self.assertEqual(client.get("/api/v1/employees").status_code, 401)
            app.extensions["engine"].dispose()

    def test_login_redirect_naar_cognito(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "COGNITO_DOMAIN": "https://cs3-test.auth.eu-central-1.amazoncognito.com",
                "COGNITO_CLIENT_ID": "abc123",
            }):
                app = create_app(database_url=f"sqlite:///{Path(tmp) / 'y.db'}",
                                 seed_demo=False, dev_auth=False)
            client = app.test_client()
            antwoord = client.get("/login")
            self.assertEqual(antwoord.status_code, 302)
            self.assertIn("/oauth2/authorize", antwoord.headers["Location"])
            app.extensions["engine"].dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
