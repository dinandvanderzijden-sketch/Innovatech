#!/usr/bin/env python3
"""Tests voor de CS3 identity lifecycle (geen cloud of boto3 nodig)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HIER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HIER))

import lifecycle as lc  # noqa: E402


class BasisTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.pad = Path(self.tmp.name)
        self.config = lc.laad_config(HIER / "rollen.json")
        self.repo = lc.Repository(self.pad / "medewerkers.db")
        self.identiteit = lc.LokaleIdentiteit(self.pad / "identity.json")
        self.cognito = lc.LokaleCognito(self.pad / "cognito.json")
        self.audit = lc.AuditLog(self.pad / "audit.log")
        self.service = lc.LifecycleService(
            self.repo, self.identiteit, self.cognito, self.audit, self.config,
            slaap=lambda _: None,
        )
        self.repo.add(2001, "Test", "Gebruiker", "Development", "developer")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def audit_tekst(self) -> str:
        return (self.pad / "audit.log").read_text(encoding="utf-8")


class JoinTests(BasisTest):
    def test_join_maakt_account_en_groepen(self) -> None:
        resultaat = self.service.join(2001)

        self.assertTrue(resultaat.gewijzigd)
        self.assertEqual(resultaat.status, lc.Status.ACTIVE)
        self.assertEqual(self.repo.get(2001).status, lc.Status.ACTIVE)

        uid = self.identiteit.zoek_user("test.gebruiker")
        self.assertIsNotNone(uid)
        self.assertEqual(
            set(self.identiteit.groepen_van(uid)),
            {"ino-alle-medewerkers", "ino-developers"},
        )
        self.assertEqual(
            self.cognito.groepen_van("test.gebruiker"),
            {"portal-developer"},
        )
        self.assertIn("join_klaar", self.audit_tekst())

    def test_join_is_idempotent(self) -> None:
        self.service.join(2001)
        leden_aantal = len(self.identiteit.d["memberships"])
        resultaat = self.service.join(2001)

        self.assertFalse(resultaat.gewijzigd)
        self.assertEqual(len(self.identiteit.d["memberships"]), leden_aantal)
        import json
        acties = [json.loads(r)["actie"] for r in self.audit_tekst().splitlines()]
        self.assertEqual(acties.count("account_aangemaakt"), 1)

    def test_join_na_offboarded_is_geblokkeerd(self) -> None:
        self.service.join(2001)
        self.service.leave(2001)
        with self.assertRaises(lc.ValidationError):
            self.service.join(2001)

    def test_onbekende_rol_geeft_fout(self) -> None:
        with self.assertRaises(lc.ValidationError):
            self.config.groepen_voor("bestaat-niet")


class MoveTests(BasisTest):
    def test_move_wisselt_groepen(self) -> None:
        self.service.join(2001)
        self.service.move(2001, "it-beheerder")

        uid = self.identiteit.zoek_user("test.gebruiker")
        self.assertEqual(
            set(self.identiteit.groepen_van(uid)),
            {"ino-alle-medewerkers", "ino-platform-admins"},
        )
        self.assertEqual(self.repo.get(2001).rol, "it-beheerder")
        self.assertEqual(
            self.cognito.groepen_van("test.gebruiker"), {"portal-beheerder"}
        )

    def test_move_zonder_account_faalt(self) -> None:
        with self.assertRaises(lc.ValidationError):
            self.service.move(2001, "auditor")


class LeaveTests(BasisTest):
    def test_leave_trekt_alles_in(self) -> None:
        self.service.join(2001)
        self.cognito.d["users"]["test.gebruiker"]["sessies"] = 3
        self.cognito._bewaar()

        resultaat = self.service.leave(2001)

        self.assertTrue(resultaat.gewijzigd)
        self.assertEqual(self.repo.get(2001).status, lc.Status.OFFBOARDED)
        uid = self.identiteit.zoek_user("test.gebruiker")
        self.assertEqual(self.identiteit.groepen_van(uid), {})
        self.assertTrue(self.cognito.d["users"]["test.gebruiker"]["uitgeschakeld"])
        self.assertEqual(self.cognito.d["users"]["test.gebruiker"]["sessies"], 0)
        self.assertEqual(self.cognito.groepen_van("test.gebruiker"), set())

        tekst = self.audit_tekst()
        for actie in ("cognito_sessies_ingetrokken", "cognito_uitgeschakeld", "leave_klaar"):
            self.assertIn(actie, tekst)

    def test_leave_is_idempotent(self) -> None:
        self.service.join(2001)
        self.service.leave(2001)
        resultaat = self.service.leave(2001)
        self.assertFalse(resultaat.gewijzigd)

    def test_hard_leave_verwijdert_accounts(self) -> None:
        self.service.join(2001)
        self.service.leave(2001, hard=True)
        self.assertIsNone(self.identiteit.zoek_user("test.gebruiker"))
        self.assertIsNone(self.cognito.zoek_user("test.gebruiker"))

    def test_leave_werkt_ook_zonder_account(self) -> None:
        resultaat = self.service.leave(2001)
        self.assertTrue(resultaat.gewijzigd)
        self.assertEqual(self.repo.get(2001).status, lc.Status.OFFBOARDED)


class FoutafhandelingTests(BasisTest):
    def test_transiente_fout_wordt_opnieuw_geprobeerd(self) -> None:
        class Flaky(lc.LokaleIdentiteit):
            def __init__(self, pad: Path):
                super().__init__(pad)
                self.fouten = 2
                self.pogingen = 0

            def maak_user(self, *args, **kwargs):
                self.pogingen += 1
                if self.fouten:
                    self.fouten -= 1
                    raise lc.TransientError("throttle")
                return super().maak_user(*args, **kwargs)

        flaky = Flaky(self.pad / "flaky.json")
        service = lc.LifecycleService(
            self.repo, flaky, self.cognito, self.audit, self.config,
            pogingen=3, slaap=lambda _: None,
        )
        service.join(2001)
        self.assertEqual(flaky.pogingen, 3)
        self.assertEqual(self.repo.get(2001).status, lc.Status.ACTIVE)

    def test_permanente_fout_zet_status_failed(self) -> None:
        class Kapot(lc.LokaleIdentiteit):
            def maak_user(self, *args, **kwargs):
                raise lc.PermanentError("geen rechten")

        service = lc.LifecycleService(
            self.repo, Kapot(self.pad / "kapot.json"), self.cognito,
            self.audit, self.config, slaap=lambda _: None,
        )
        with self.assertRaises(lc.PermanentError):
            service.join(2001)

        m = self.repo.get(2001)
        self.assertEqual(m.status, lc.Status.FAILED)
        self.assertIn("geen rechten", m.fout or "")
        self.assertIn("join_mislukt", self.audit_tekst())

    def test_console_disable_wordt_handmatige_stap(self) -> None:
        class Console(lc.LokaleIdentiteit):
            def schakel_uit(self, uid: str) -> None:
                raise lc.ManualStepRequired("console")

        service = lc.LifecycleService(
            self.repo, Console(self.pad / "console.json"), self.cognito,
            self.audit, self.config, slaap=lambda _: None,
        )
        service.join(2001)
        service.leave(2001)

        self.assertEqual(self.repo.get(2001).status, lc.Status.OFFBOARDED)
        self.assertIn("handmatige_consolestap", self.audit_tekst())

    def test_statusovergang_is_beveiligd(self) -> None:
        with self.assertRaises(lc.TransitionConflict):
            self.repo.transition(2001, [lc.Status.ACTIVE], lc.Status.OFFBOARDED)


class AuditTests(BasisTest):
    def test_audit_bevat_geen_pii(self) -> None:
        self.service.join(2001)
        self.service.leave(2001)
        tekst = self.audit_tekst()
        self.assertNotIn("Test", tekst)
        self.assertNotIn("Gebruiker", tekst)
        self.assertNotIn("test.gebruiker@", tekst)

    def test_audit_heeft_correlatie_id(self) -> None:
        self.service.join(2001)
        import json
        regels = [json.loads(r) for r in self.audit_tekst().splitlines()]
        self.assertTrue(all(r["correlatie_id"] for r in regels))
        self.assertEqual(len({r["correlatie_id"] for r in regels}), 1)


class ConfigTests(unittest.TestCase):
    def test_rollen_komen_overeen_met_het_ontwerp(self) -> None:
        config = lc.laad_config(HIER / "rollen.json")
        self.assertEqual(
            set(config.rollen),
            {"developer", "hr-medewerker", "it-beheerder", "auditor"},
        )
        for rol in config.rollen.values():
            self.assertTrue(rol.groepen, rol.naam)
            self.assertTrue(rol.cognito_groepen, rol.naam)
        self.assertEqual(config.basisgroep, "ino-alle-medewerkers")

    def test_sync_verwerkt_pending_en_actief(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pad = Path(tmp.name)
        config = lc.laad_config(HIER / "rollen.json")
        repo = lc.Repository(pad / "db.sqlite")
        repo.add(3001, "Een", "Pending", "IT", "developer", lc.Status.PENDING)
        repo.add(3002, "Een", "Actief", "IT", "auditor", lc.Status.ACTIVE)
        service = lc.LifecycleService(
            repo, lc.LokaleIdentiteit(pad / "id.json"),
            lc.LokaleCognito(pad / "cog.json"), lc.AuditLog(pad / "audit.log"),
            config, slaap=lambda _: None,
        )
        teller = service.sync()
        self.assertEqual(teller["join"], 2)
        self.assertEqual(repo.get(3001).status, lc.Status.ACTIVE)
        self.assertEqual(repo.get(3002).status, lc.Status.ACTIVE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
