#!/usr/bin/env python3
"""CS3 identity lifecycle — implementatie van het ontwerp (hoofdstuk 4.3, 4.4 en 4.11).

Dit script voert de identity-kant van de employee lifecycle uit:
  medewerkerstabel -> Identity Center -> Cognito -> audit-log

Het is bewust klein en testbaar gehouden. Dezelfde stappen zijn later in
Step Functions te zetten; de namen van de stappen komen overeen met het ontwerp.

Providers:
  lokaal  - JSON-bestanden, geen cloud nodig (demo en tests)
  aws     - AWS IAM Identity Center (identitystore + sso-admin)
  cognito - lokaal JSON-bestand of Amazon Cognito (cognito-idp)

De echte maatregel bij offboarding (ontwerp 4.11):
  1. alle Identity Center-groepen intrekken;
  2. Cognito-sessies intrekken (AdminUserGlobalSignOut);
  3. het Cognito-account uitschakelen (AdminDisableUser);
  4. Identity Center uitschakelen: consolestap, dus expliciet als handmatige
     stap vastleggen in de audit;
  5. optioneel hard verwijderen.

Statusovergangen volgen het ontwerp:
  PENDING -> PROVISIONING -> ACTIVE
                    |
                    +-> FAILED
  ACTIVE/PENDING/FAILED -> OFFBOARDING -> OFFBOARDED
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
from contextlib import contextmanager
import json
import os
import sqlite3
import sys
import time
import unicodedata
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable

HIER = Path(__file__).resolve().parent
DATA_PAD = Path(os.environ.get("CS3_DATA", HIER / "data"))
ROLLEN_PAD = Path(os.environ.get("CS3_ROLLEN", HIER / "rollen.json"))
EMAILDOMEIN = os.environ.get("CS3_DOMEIN", "innovatech.example")


# --------------------------------------------------------------------------- fouten

class LifecycleError(Exception):
    """Basis voor alle verwachte lifecycle-fouten."""


class ValidationError(LifecycleError):
    """Ongeldige invoer of een status waarin de actie niet mag."""


class TransientError(LifecycleError):
    """Tijdelijke fout; de aanroep mag opnieuw."""


class PermanentError(LifecycleError):
    """Blijvende fout; opnieuw proberen helpt niet."""


class ManualStepRequired(LifecycleError):
    """Een stap die alleen in de console kan (Identity Center disable)."""


class TransitionConflict(LifecycleError):
    """De status is intussen door iemand anders gewijzigd."""


# --------------------------------------------------------------------------- status

class Status(str, Enum):
    PENDING = "PENDING"
    PROVISIONING = "PROVISIONING"
    ACTIVE = "ACTIVE"
    FAILED = "FAILED"
    OFFBOARDING = "OFFBOARDING"
    OFFBOARDED = "OFFBOARDED"


# --------------------------------------------------------------------------- hulpjes

def nu() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def gebruikersnaam(voornaam: str, achternaam: str) -> str:
    """'Mohamed', 'El Amrani' -> 'mohamed.elamrani'."""
    ruw = f"{voornaam}.{achternaam}".lower().replace(" ", "")
    return unicodedata.normalize("NFKD", ruw).encode("ascii", "ignore").decode()


def met_retry(fn: Callable[..., Any], *args: Any, pogingen: int = 3,
              wachttijden: tuple[float, ...] = (0.05, 0.1, 0.2),
              slaap: Callable[[float], None] = time.sleep, **kwargs: Any) -> Any:
    """Voer fn uit en probeer alleen bij TransientError opnieuw."""
    laatste: Exception | None = None
    for poging in range(pogingen):
        try:
            return fn(*args, **kwargs)
        except TransientError as fout:
            laatste = fout
            if poging + 1 < pogingen:
                slaap(wachttijden[min(poging, len(wachttijden) - 1)])
    assert laatste is not None
    raise laatste


# --------------------------------------------------------------------------- config

@dataclass(frozen=True)
class Rol:
    naam: str
    groepen: tuple[str, ...]
    cognito_groepen: tuple[str, ...]
    apps: tuple[str, ...]
    geen_toegang: tuple[str, ...]
    bijzonderheden: str


@dataclass(frozen=True)
class Config:
    basisgroep: str
    prefixen: tuple[str, ...]
    rollen: dict[str, Rol]
    groepen: dict[str, dict[str, str]]

    def groepen_voor(self, rol: str) -> list[str]:
        if rol not in self.rollen:
            raise ValidationError(
                f"Rol '{rol}' bestaat niet. Kies uit: {', '.join(sorted(self.rollen))}"
            )
        return sorted({self.basisgroep, *self.rollen[rol].groepen})

    def cognito_groepen_voor(self, rol: str) -> list[str]:
        return list(self.rollen[rol].cognito_groepen)


def laad_config(pad: Path = ROLLEN_PAD) -> Config:
    data = json.loads(Path(pad).read_text(encoding="utf-8"))
    rollen: dict[str, Rol] = {}
    for naam, r in data["rollen"].items():
        rollen[naam] = Rol(
            naam=naam,
            groepen=tuple(r.get("groepen", [])),
            cognito_groepen=tuple(r.get("cognito_groepen", [])),
            apps=tuple(r.get("apps", [])),
            geen_toegang=tuple(r.get("geen_toegang", [])),
            bijzonderheden=r.get("bijzonderheden", ""),
        )

    verplicht = {"developer", "hr-medewerker", "it-beheerder", "auditor"}
    ontbreekt = verplicht - set(rollen)
    if ontbreekt:
        raise ValidationError(f"Rollen ontbreken in {pad}: {', '.join(sorted(ontbreekt))}")

    basis = data.get("basisgroep")
    if not basis:
        raise ValidationError("basisgroep ontbreekt in rollen.json")

    return Config(
        basisgroep=basis,
        prefixen=tuple(data.get("beheerde_prefixen", ["ino-", "portal-"])),
        rollen=rollen,
        groepen=data.get("groepen", {}),
    )


# --------------------------------------------------------------------------- audit

class AuditLog:
    """Append-only JSONL. Geen namen of e-mailadressen: alleen ID en correlatie-ID."""

    def __init__(self, pad: Path, actor: str | None = None):
        self.pad = Path(pad)
        self.pad.parent.mkdir(parents=True, exist_ok=True)
        self.actor = actor or os.environ.get("CS3_UITVOERDER") or getpass.getuser()

    def _regel(self, correlatie_id: str, actie: str, medewerker_id: int | None,
               resultaat: str, detail: dict[str, Any] | None) -> dict[str, Any]:
        regel: dict[str, Any] = {
            "tijd": nu(),
            "correlatie_id": correlatie_id,
            "uitvoerder": self.actor,
            "actie": actie,
            "medewerker_id": medewerker_id,
            "resultaat": resultaat,
        }
        if detail:
            regel["detail"] = detail
        return regel

    def record(self, correlatie_id: str, actie: str, medewerker_id: int | None,
               resultaat: str = "ok", detail: dict[str, Any] | None = None) -> None:
        regel = self._regel(correlatie_id, actie, medewerker_id, resultaat, detail)
        with self.pad.open("a", encoding="utf-8") as f:
            f.write(json.dumps(regel, ensure_ascii=False) + "\n")

    def lees(self, aantal: int | None = 20) -> list[dict[str, Any]]:
        if not self.pad.exists():
            return []
        regels = [json.loads(r) for r in self.pad.read_text(encoding="utf-8").splitlines() if r]
        return regels[-aantal:] if aantal else regels


class S3AuditLog(AuditLog):
    """Audit-log als losse JSON-objecten in S3; geschikt voor de AWS-omgeving."""

    def __init__(self, bucket: str, prefix: str = "audit/", actor: str | None = None,
                 s3_client: Any = None):
        self.bucket = bucket
        self.prefix = prefix.rstrip("/") + "/"
        self.actor = actor or os.environ.get("CS3_UITVOERDER") or getpass.getuser()
        if s3_client is None:
            try:
                import boto3
            except ImportError as exc:
                raise PermanentError(
                    "boto3 ontbreekt voor de S3-audit; voer uit: "
                    "python3 -m pip install -r requirements.txt"
                ) from exc
            s3_client = boto3.client("s3")
        self.s3 = s3_client

    def record(self, correlatie_id: str, actie: str, medewerker_id: int | None,
               resultaat: str = "ok", detail: dict[str, Any] | None = None) -> None:
        regel = self._regel(correlatie_id, actie, medewerker_id, resultaat, detail)
        nu_utc = dt.datetime.now(dt.timezone.utc)
        sleutel = f"{self.prefix}{nu_utc:%Y/%m/%d}/{uuid.uuid4().hex}.json"
        self.s3.put_object(
            Bucket=self.bucket, Key=sleutel,
            Body=json.dumps(regel, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json", ServerSideEncryption="AES256",
        )

    def lees(self, aantal: int | None = 20) -> list[dict[str, Any]]:
        paginator = self.s3.get_paginator("list_objects_v2")
        sleutels: list[str] = []
        for pagina in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix):
            sleutels.extend(obj["Key"] for obj in pagina.get("Contents", []))
        sleutels.sort()
        if aantal:
            sleutels = sleutels[-aantal:]
        regels: list[dict[str, Any]] = []
        for sleutel in sleutels:
            obj = self.s3.get_object(Bucket=self.bucket, Key=sleutel)
            regels.append(json.loads(obj["Body"].read().decode("utf-8")))
        return regels


# --------------------------------------------------------------------------- database

@dataclass
class Medewerker:
    id: int
    voornaam: str
    achternaam: str
    email: str
    afdeling: str
    rol: str
    status: Status
    correlatie_id: str | None = None
    fout: str | None = None
    gewijzigd: str = ""

    @property
    def username(self) -> str:
        return gebruikersnaam(self.voornaam, self.achternaam)


class Repository:
    """SQLite als demo van de Aurora PostgreSQL-tabel uit het ontwerp."""

    def __init__(self, pad: Path):
        self.pad = Path(pad)
        self.pad.parent.mkdir(parents=True, exist_ok=True)
        self._schema()

    def _con(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.pad)
        con.row_factory = sqlite3.Row
        return con

    @contextmanager
    def _verbinding(self):
        con = self._con()
        try:
            with con:
                yield con
        finally:
            con.close()

    def _schema(self) -> None:
        with self._verbinding() as con:
            con.execute(
                """CREATE TABLE IF NOT EXISTS employees (
                       id          INTEGER PRIMARY KEY,
                       voornaam    TEXT NOT NULL,
                       achternaam  TEXT NOT NULL,
                       email       TEXT NOT NULL UNIQUE,
                       afdeling    TEXT NOT NULL,
                       rol         TEXT NOT NULL,
                       status      TEXT NOT NULL CHECK (status IN
                                   ('PENDING','PROVISIONING','ACTIVE','FAILED','OFFBOARDING','OFFBOARDED')),
                       correlatie_id TEXT,
                       fout        TEXT,
                       gewijzigd   TEXT NOT NULL
                   )"""
            )

    def reset(self, medewerkers: Iterable[tuple] | None = None) -> None:
        with self._verbinding() as con:
            con.execute("DELETE FROM employees")
        if medewerkers:
            for rij in medewerkers:
                self.add(*rij)

    def add(self, mid: int, voornaam: str, achternaam: str, afdeling: str,
            rol: str, status: Status = Status.PENDING) -> None:
        email = f"{gebruikersnaam(voornaam, achternaam)}@{EMAILDOMEIN}"
        with self._verbinding() as con:
            con.execute(
                "INSERT INTO employees VALUES (?,?,?,?,?,?,?,?,?,?)",
                (mid, voornaam, achternaam, email, afdeling, rol, status.value, None, None, nu()),
            )

    def get(self, mid: int) -> Medewerker:
        with self._verbinding() as con:
            rij = con.execute("SELECT * FROM employees WHERE id = ?", (mid,)).fetchone()
        if rij is None:
            raise ValidationError(f"Medewerker {mid} staat niet in de database")
        return self._naar_medewerker(rij)

    def all(self) -> list[Medewerker]:
        with self._verbinding() as con:
            rijen = con.execute("SELECT * FROM employees ORDER BY id").fetchall()
        return [self._naar_medewerker(r) for r in rijen]

    def _naar_medewerker(self, rij: sqlite3.Row) -> Medewerker:
        return Medewerker(
            id=rij["id"], voornaam=rij["voornaam"], achternaam=rij["achternaam"],
            email=rij["email"], afdeling=rij["afdeling"], rol=rij["rol"],
            status=Status(rij["status"]), correlatie_id=rij["correlatie_id"],
            fout=rij["fout"], gewijzigd=rij["gewijzigd"],
        )

    def transition(self, mid: int, van: Iterable[Status], naar: Status,
                   correlatie_id: str | None = None, fout: str | None = None) -> None:
        van_waarden = tuple(s.value for s in van)
        placeholders = ",".join("?" for _ in van_waarden)
        with self._verbinding() as con:
            cursor = con.execute(
                f"""UPDATE employees
                    SET status = ?, correlatie_id = COALESCE(?, correlatie_id),
                        fout = ?, gewijzigd = ?
                    WHERE id = ? AND status IN ({placeholders})""",
                (naar.value, correlatie_id, fout, nu(), mid, *van_waarden),
            )
        if cursor.rowcount != 1:
            raise TransitionConflict(
                f"Medewerker {mid} kon niet van {[s.value for s in van]} naar {naar.value}"
            )

    def set_rol(self, mid: int, rol: str) -> None:
        with self._verbinding() as con:
            con.execute("UPDATE employees SET rol = ?, gewijzigd = ? WHERE id = ?",
                        (rol, nu(), mid))


# --------------------------------------------------------------------------- providers

class LokaleIdentiteit:
    """Nep-Identity Center in JSON. Zelfde interface als de AWS-provider."""

    naam = "lokaal"
    kan_gebruiker_aanmaken = True

    def __init__(self, pad: Path):
        self.pad = Path(pad)
        self.pad.parent.mkdir(parents=True, exist_ok=True)
        if self.pad.exists():
            self.d = json.loads(self.pad.read_text(encoding="utf-8"))
        else:
            self.d = {"users": {}, "groups": {}, "memberships": []}
            self._bewaar()

    def _bewaar(self) -> None:
        self.pad.write_text(json.dumps(self.d, indent=2, ensure_ascii=False), encoding="utf-8")

    def zoek_user(self, username: str) -> str | None:
        user = self.d["users"].get(username)
        return user["id"] if user else None

    def maak_user(self, username: str, voornaam: str, achternaam: str, email: str) -> str:
        if username in self.d["users"]:
            return self.d["users"][username]["id"]
        uid = "u-" + uuid.uuid4().hex[:12]
        self.d["users"][username] = {"id": uid, "actief": True}
        self._bewaar()
        return uid

    def schakel_uit(self, uid: str) -> None:
        for user in self.d["users"].values():
            if user["id"] == uid:
                user["actief"] = False
                self._bewaar()
                return
        raise PermanentError(f"Identity Center-gebruiker {uid} bestaat niet")

    def verwijder_user(self, uid: str) -> None:
        naam = next((n for n, u in self.d["users"].items() if u["id"] == uid), None)
        if naam:
            del self.d["users"][naam]
            self.d["memberships"] = [m for m in self.d["memberships"] if m["user_id"] != uid]
            self._bewaar()

    def zoek_groep(self, naam: str) -> str | None:
        groep = self.d["groups"].get(naam)
        return groep["id"] if groep else None

    def maak_groep(self, naam: str, omschrijving: str = "") -> str:
        if naam not in self.d["groups"]:
            self.d["groups"][naam] = {"id": "g-" + uuid.uuid4().hex[:12], "omschrijving": omschrijving}
            self._bewaar()
        return self.d["groups"][naam]["id"]

    def groepen_van(self, uid: str) -> dict[str, str]:
        resultaat: dict[str, str] = {}
        for m in self.d["memberships"]:
            if m["user_id"] == uid:
                for naam, groep in self.d["groups"].items():
                    if groep["id"] == m["group_id"]:
                        resultaat[naam] = m["id"]
        return resultaat

    def voeg_toe(self, uid: str, gid: str) -> str:
        for m in self.d["memberships"]:
            if m["user_id"] == uid and m["group_id"] == gid:
                return m["id"]
        membership_id = "m-" + uuid.uuid4().hex[:12]
        self.d["memberships"].append({"id": membership_id, "user_id": uid, "group_id": gid})
        self._bewaar()
        return membership_id

    def verwijder_lidmaatschap(self, uid: str, membership_id: str) -> None:
        self.d["memberships"] = [m for m in self.d["memberships"] if m["id"] != membership_id]
        self._bewaar()


class LokaleCognito:
    """Nep-Cognito in JSON, inclusief sessies en groepen."""

    naam = "lokaal"
    kan_gebruiker_aanmaken = True

    def __init__(self, pad: Path):
        self.pad = Path(pad)
        self.pad.parent.mkdir(parents=True, exist_ok=True)
        if self.pad.exists():
            self.d = json.loads(self.pad.read_text(encoding="utf-8"))
        else:
            self.d = {"users": {}, "groups": {}}
            self._bewaar()

    def _bewaar(self) -> None:
        self.pad.write_text(json.dumps(self.d, indent=2, ensure_ascii=False), encoding="utf-8")

    def zoek_user(self, username: str, email: str | None = None) -> str | None:
        return username if username in self.d["users"] else None

    def maak_user(self, username: str, email: str) -> str:
        if username not in self.d["users"]:
            self.d["users"][username] = {
                "id": "c-" + uuid.uuid4().hex[:12],
                "uitgeschakeld": False,
                "sessies": 0,
            }
            self._bewaar()
        return username

    def trek_sessies_in(self, username: str) -> None:
        if username not in self.d["users"]:
            return
        self.d["users"][username]["sessies"] = 0
        self._bewaar()

    def schakel_uit(self, username: str) -> None:
        if username not in self.d["users"]:
            return
        self.d["users"][username]["uitgeschakeld"] = True
        self.d["users"][username]["sessies"] = 0
        self._bewaar()

    def verwijder_user(self, username: str) -> None:
        self.d["users"].pop(username, None)
        for leden in self.d["groups"].values():
            if username in leden:
                leden.remove(username)
        self._bewaar()

    def zorg_groep(self, naam: str) -> None:
        self.d["groups"].setdefault(naam, [])
        self._bewaar()

    def groepen_van(self, username: str) -> set[str]:
        return {naam for naam, leden in self.d["groups"].items() if username in leden}

    def voeg_toe_aan_groep(self, username: str, groep: str) -> None:
        self.zorg_groep(groep)
        if username not in self.d["groups"][groep]:
            self.d["groups"][groep].append(username)
            self._bewaar()

    def verwijder_uit_groep(self, username: str, groep: str) -> None:
        if username in self.d["groups"].get(groep, []):
            self.d["groups"][groep].remove(username)
            self._bewaar()


# --------------------------------------------------------------------------- AWS

def _aws_fout(exc: Exception, actie: str) -> LifecycleError:
    code = ""
    try:
        code = exc.response["Error"]["Code"]  # type: ignore[attr-defined]
    except Exception:
        pass
    if code in {"ThrottlingException", "TooManyRequestsException", "RequestLimitExceeded",
                "ProvisionedThroughputExceededException"}:
        return TransientError(f"{actie}: tijdelijke AWS-fout ({code})")
    if code in {"ExpiredToken", "ExpiredTokenException", "InvalidClientTokenId",
                "UnrecognizedClientException"}:
        return PermanentError(
            "De AWS-sessie is verlopen. Voer 'aws sso login' of 'aws configure' opnieuw uit."
        )
    return PermanentError(f"{actie}: {code or type(exc).__name__}: {exc}")


class AwsIdentityCenter:
    """AWS IAM Identity Center. De console-only disable is bewust een handmatige stap."""

    naam = "aws"
    kan_gebruiker_aanmaken = True

    def __init__(self, regio: str | None = None, store_id: str | None = None):
        try:
            import boto3  # lokaal geïmporteerd: de demo heeft boto3 niet nodig
        except ImportError as exc:
            raise PermanentError(
                "boto3 ontbreekt; voer uit: python3 -m pip install -r requirements.txt"
            ) from exc

        self.regio = regio or os.environ.get("AWS_REGION", "eu-central-1")
        self.identitystore = boto3.client("identitystore", region_name=self.regio)
        self.sso = boto3.client("sso-admin", region_name=self.regio)
        self.store_id = store_id or os.environ.get("ILM_IDENTITY_STORE_ID") or self._zoek_store()

    def _zoek_store(self) -> str:
        try:
            instanties = self.sso.list_instances().get("Instances", [])
        except Exception as exc:
            raise _aws_fout(exc, "list-instances") from exc
        if not instanties:
            raise PermanentError(
                "Geen IAM Identity Center-instance gevonden. Zet Identity Center aan "
                "of gebruik --provider lokaal."
            )
        return instanties[0]["IdentityStoreId"]

    def _call(self, actie: str, fn: Callable[..., Any], **kwargs: Any) -> Any:
        try:
            return fn(**kwargs)
        except Exception as exc:
            raise _aws_fout(exc, actie) from exc

    def zoek_user(self, username: str) -> str | None:
        try:
            antwoord = self.identitystore.get_user_id(
                IdentityStoreId=self.store_id,
                AlternateIdentifier={"UniqueAttribute": {
                    "AttributePath": "userName", "AttributeValue": username}},
            )
            return antwoord["UserId"]
        except self.identitystore.exceptions.ResourceNotFoundException:
            return None
        except Exception as exc:
            raise _aws_fout(exc, "get_user_id") from exc

    def maak_user(self, username: str, voornaam: str, achternaam: str, email: str) -> str:
        bestaand = self.zoek_user(username)
        if bestaand:
            return bestaand
        antwoord = self._call(
            "create_user", self.identitystore.create_user,
            IdentityStoreId=self.store_id, UserName=username,
            DisplayName=f"{voornaam} {achternaam}",
            Name={"GivenName": voornaam, "FamilyName": achternaam},
            Emails=[{"Value": email, "Type": "work", "Primary": True}],
        )
        return antwoord["UserId"]

    def schakel_uit(self, uid: str) -> None:
        raise ManualStepRequired(
            "Identity Center heeft geen API om een gebruiker uit te schakelen; "
            "disable gebeurt in de console."
        )

    def verwijder_user(self, uid: str) -> None:
        self._call("delete_user", self.identitystore.delete_user,
                   IdentityStoreId=self.store_id, UserId=uid)

    def zoek_groep(self, naam: str) -> str | None:
        try:
            antwoord = self.identitystore.get_group_id(
                IdentityStoreId=self.store_id,
                AlternateIdentifier={"UniqueAttribute": {
                    "AttributePath": "displayName", "AttributeValue": naam}},
            )
            return antwoord["GroupId"]
        except self.identitystore.exceptions.ResourceNotFoundException:
            return None
        except Exception as exc:
            raise _aws_fout(exc, "get_group_id") from exc

    def maak_groep(self, naam: str, omschrijving: str = "") -> str:
        bestaand = self.zoek_groep(naam)
        if bestaand:
            return bestaand
        antwoord = self._call(
            "create_group", self.identitystore.create_group,
            IdentityStoreId=self.store_id, DisplayName=naam, Description=omschrijving,
        )
        return antwoord["GroupId"]

    def groepen_van(self, uid: str) -> dict[str, str]:
        resultaat: dict[str, str] = {}
        paginator = self.identitystore.get_paginator("list_group_memberships_for_member")
        try:
            for pagina in paginator.paginate(IdentityStoreId=self.store_id, MemberId=uid):
                for m in pagina.get("GroupMemberships", []):
                    groep = self.identitystore.describe_group(
                        IdentityStoreId=self.store_id, GroupId=m["GroupId"])
                    resultaat[groep["DisplayName"]] = m["MembershipId"]
        except Exception as exc:
            raise _aws_fout(exc, "list_group_memberships_for_member") from exc
        return resultaat

    def voeg_toe(self, uid: str, gid: str) -> str:
        try:
            antwoord = self.identitystore.create_group_membership(
                IdentityStoreId=self.store_id, GroupId=gid, MemberId={"UserId": uid})
            return antwoord["MembershipId"]
        except self.identitystore.exceptions.ConflictException:
            for groep, membership in self.groepen_van(uid).items():
                if self.zoek_groep(groep) == gid:
                    return membership
            raise PermanentError("Lidmaatschap bestaat al maar kon niet worden gevonden")
        except Exception as exc:
            raise _aws_fout(exc, "create_group_membership") from exc

    def verwijder_lidmaatschap(self, uid: str, membership_id: str) -> None:
        self._call("delete_group_membership", self.identitystore.delete_group_membership,
                   IdentityStoreId=self.store_id, MembershipId=membership_id)


class AwsCognito:
    """Amazon Cognito user pool; Cognito is de OIDC-facade van het portaal."""

    naam = "cognito"
    kan_gebruiker_aanmaken = False  # federatie: de gebruiker ontstaat bij de eerste login

    def __init__(self, pool_id: str | None = None, regio: str | None = None):
        try:
            import boto3
        except ImportError as exc:
            raise PermanentError(
                "boto3 ontbreekt; voer uit: python3 -m pip install -r requirements.txt"
            ) from exc

        self.regio = regio or os.environ.get("AWS_REGION", "eu-central-1")
        self.pool_id = pool_id or os.environ.get("ILM_COGNITO_POOL_ID")
        if not self.pool_id:
            raise PermanentError("ILM_COGNITO_POOL_ID ontbreekt voor de Cognito-provider")
        self.client = boto3.client("cognito-idp", region_name=self.regio)

    def _call(self, actie: str, fn: Callable[..., Any], **kwargs: Any) -> Any:
        try:
            return fn(**kwargs)
        except Exception as exc:
            code = ""
            try:
                code = exc.response["Error"]["Code"]  # type: ignore[attr-defined]
            except Exception:
                pass
            if code in {"UserNotFoundException", "ResourceNotFoundException",
                        "GroupNotFoundException"}:
                return None
            raise _aws_fout(exc, actie) from exc

    def zoek_user(self, username: str, email: str | None = None) -> str | None:
        antwoord = self._call("admin_get_user", self.client.admin_get_user,
                              UserPoolId=self.pool_id, Username=username)
        if antwoord:
            return antwoord["Username"]
        if email:
            resultaat = self._call(
                "list_users", self.client.list_users,
                UserPoolId=self.pool_id, Filter=f'email = "{email}"',
            )
            gebruikers = resultaat.get("Users", []) if resultaat else []
            if gebruikers:
                return gebruikers[0]["Username"]
        return None

    def maak_user(self, username: str, email: str) -> str:
        # username_attributes = ["email"]: Cognito verwacht het e-mailadres.
        self._call("admin_create_user", self.client.admin_create_user,
                   UserPoolId=self.pool_id, Username=email,
                   UserAttributes=[{"Name": "email", "Value": email},
                                   {"Name": "email_verified", "Value": "true"}],
                   MessageAction="SUPPRESS")
        return email

    def trek_sessies_in(self, username: str) -> None:
        self._call("admin_user_global_sign_out", self.client.admin_user_global_sign_out,
                   UserPoolId=self.pool_id, Username=username)

    def schakel_uit(self, username: str) -> None:
        self._call("admin_disable_user", self.client.admin_disable_user,
                   UserPoolId=self.pool_id, Username=username)

    def verwijder_user(self, username: str) -> None:
        self._call("admin_delete_user", self.client.admin_delete_user,
                   UserPoolId=self.pool_id, Username=username)

    def zorg_groep(self, naam: str) -> None:
        bestaand = self._call("get_group", self.client.get_group,
                              UserPoolId=self.pool_id, GroupName=naam)
        if bestaand:
            return
        self._call("create_group", self.client.create_group,
                   UserPoolId=self.pool_id, GroupName=naam)

    def groepen_van(self, username: str) -> set[str]:
        antwoord = self._call("admin_list_groups_for_user",
                              self.client.admin_list_groups_for_user,
                              UserPoolId=self.pool_id, Username=username)
        if not antwoord:
            return set()
        return {g["GroupName"] for g in antwoord.get("Groups", [])}

    def voeg_toe_aan_groep(self, username: str, groep: str) -> None:
        self.zorg_groep(groep)
        self._call("admin_add_user_to_group", self.client.admin_add_user_to_group,
                   UserPoolId=self.pool_id, Username=username, GroupName=groep)

    def verwijder_uit_groep(self, username: str, groep: str) -> None:
        self._call("admin_remove_user_from_group", self.client.admin_remove_user_from_group,
                   UserPoolId=self.pool_id, Username=username, GroupName=groep)


class AwsCognitoIdentity(AwsCognito):
    """Cognito-only fallback als IAM Identity Center niet beschikbaar is.

    Dezelfde interface als de Identity Center-provider, maar gebruikers en
    groepen staan in de Cognito user pool. Handig voor accounts waar
    Identity Center niet aan staat of door een SCP wordt geblokkeerd.
    """

    naam = "cognito"
    kan_gebruiker_aanmaken = True

    def maak_user(self, username: str, voornaam: str, achternaam: str, email: str) -> str:
        return super().maak_user(username, email)

    def zoek_groep(self, naam: str) -> str | None:
        antwoord = self._call("get_group", self.client.get_group,
                              UserPoolId=self.pool_id, GroupName=naam)
        return naam if antwoord else None

    def maak_groep(self, naam: str, omschrijving: str = "") -> str:
        self.zorg_groep(naam)
        return naam

    def groepen_van(self, uid: str) -> dict[str, str]:
        return {naam: naam for naam in super().groepen_van(uid)}

    def voeg_toe(self, uid: str, gid: str) -> str:
        self.voeg_toe_aan_groep(uid, gid)
        return gid

    def verwijder_lidmaatschap(self, uid: str, membership_id: str) -> None:
        self.verwijder_uit_groep(uid, membership_id)


# --------------------------------------------------------------------------- service

@dataclass
class Resultaat:
    medewerker_id: int
    actie: str
    status: Status
    correlatie_id: str
    gewijzigd: bool
    melding: str = ""


class LifecycleService:
    """Orkestreert de stappen uit het ontwerp; alle stappen zijn idempotent."""

    def __init__(self, repo: Repository, identiteit: Any, cognito: Any, audit: AuditLog,
                 config: Config, pogingen: int = 3,
                 slaap: Callable[[float], None] = time.sleep):
        self.repo = repo
        self.identiteit = identiteit
        self.cognito = cognito
        self.audit = audit
        self.config = config
        self.pogingen = pogingen
        self.slaap = slaap

    def _retry(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return met_retry(fn, *args, pogingen=self.pogingen, slaap=self.slaap, **kwargs)

    def _zorg_groep(self, naam: str) -> str:
        gid = self.identiteit.zoek_groep(naam)
        if gid:
            return gid
        omschrijving = self.config.groepen.get(naam, {}).get("omschrijving", "")
        return self._retry(self.identiteit.maak_groep, naam, omschrijving)

    def _sync_groepen(self, mid: int, uid: str, gewenst: list[str],
                      cid: str) -> bool:
        huidig = self.identiteit.groepen_van(uid)
        gewijzigd = False
        for groep in gewenst:
            if groep not in huidig:
                gid = self._zorg_groep(groep)
                self._retry(self.identiteit.voeg_toe, uid, gid)
                self.audit.record(cid, "groep_toegevoegd", mid, detail={"groep": groep})
                gewijzigd = True
        beheerd = {self.config.basisgroep} | {
            g for rol in self.config.rollen.values() for g in rol.groepen
        }
        for groep, membership in huidig.items():
            if groep in gewenst or groep not in beheerd:
                continue
            self._retry(self.identiteit.verwijder_lidmaatschap, uid, membership)
            self.audit.record(cid, "groep_verwijderd", mid, detail={"groep": groep})
            gewijzigd = True
        return gewijzigd

    def _sync_cognito(self, mid: int, username: str, rol: str, cid: str) -> bool:
        gewenst = self.config.cognito_groepen_voor(rol)
        email = self.repo.get(mid).email
        cuser = self.cognito.zoek_user(username, email)
        if cuser is None:
            if getattr(self.cognito, "kan_gebruiker_aanmaken", False):
                cuser = self._retry(self.cognito.maak_user, username, email)
                self.audit.record(cid, "cognito_account_aangemaakt", mid)
            else:
                self.audit.record(cid, "cognito_wacht_op_federatie", mid,
                                  detail={"reden": "gebruiker ontstaat bij eerste login"})
                return False
        huidig = self.cognito.groepen_van(cuser)
        gewijzigd = False
        for groep in gewenst:
            if groep not in huidig:
                self._retry(self.cognito.voeg_toe_aan_groep, cuser, groep)
                self.audit.record(cid, "cognito_groep_toegevoegd", mid, detail={"groep": groep})
                gewijzigd = True
        beheerd = {g for rol in self.config.rollen.values() for g in rol.cognito_groepen}
        for groep in huidig:
            if groep in gewenst or groep not in beheerd:
                continue
            self._retry(self.cognito.verwijder_uit_groep, cuser, groep)
            self.audit.record(cid, "cognito_groep_verwijderd", mid, detail={"groep": groep})
            gewijzigd = True
        return gewijzigd

    def join(self, mid: int) -> Resultaat:
        m = self.repo.get(mid)
        if m.status in (Status.OFFBOARDING, Status.OFFBOARDED):
            raise ValidationError(f"Medewerker {mid} is al vertrokken; join is niet toegestaan")
        if m.status is Status.ACTIVE:
            cid = m.correlatie_id or uuid.uuid4().hex
            uid = self.identiteit.zoek_user(m.username)
            if not uid:
                uid = self._retry(self.identiteit.maak_user, m.username, m.voornaam,
                                  m.achternaam, m.email)
                self.audit.record(cid, "account_aangemaakt", mid)
            gewijzigd = self._sync_groepen(mid, uid, self.config.groepen_voor(m.rol), cid)
            gewijzigd = self._sync_cognito(mid, m.username, m.rol, cid) or gewijzigd
            return Resultaat(mid, "join", Status.ACTIVE, cid, gewijzigd,
                             "al actief; toegang gecontroleerd")

        cid = uuid.uuid4().hex
        self.repo.transition(mid, [Status.PENDING, Status.FAILED, Status.PROVISIONING],
                             Status.PROVISIONING, cid, fout=None)
        self.audit.record(cid, "join_gestart", mid, detail={"rol": m.rol})
        try:
            uid = self.identiteit.zoek_user(m.username)
            if uid:
                self.audit.record(cid, "account_bestaat", mid)
            else:
                uid = self._retry(self.identiteit.maak_user, m.username, m.voornaam,
                                  m.achternaam, m.email)
                self.audit.record(cid, "account_aangemaakt", mid)
            self._sync_groepen(mid, uid, self.config.groepen_voor(m.rol), cid)
            self._sync_cognito(mid, m.username, m.rol, cid)
            self.repo.transition(mid, [Status.PROVISIONING], Status.ACTIVE, cid, fout=None)
            self.audit.record(cid, "join_klaar", mid)
        except LifecycleError as fout:
            self.repo.transition(mid, [Status.PROVISIONING], Status.FAILED, cid,
                                 fout=str(fout)[:500])
            self.audit.record(cid, "join_mislukt", mid, resultaat="failed",
                              detail={"fout": type(fout).__name__})
            raise
        return Resultaat(mid, "join", Status.ACTIVE, cid, True)

    def move(self, mid: int, nieuwe_rol: str) -> Resultaat:
        m = self.repo.get(mid)
        if nieuwe_rol not in self.config.rollen:
            raise ValidationError(f"Rol '{nieuwe_rol}' bestaat niet")
        if m.status is not Status.ACTIVE:
            raise ValidationError("Alleen een actieve medewerker kan van rol wisselen")
        if nieuwe_rol == m.rol:
            return self.join(mid)

        cid = uuid.uuid4().hex
        self.audit.record(cid, "move_gestart", mid,
                          detail={"van": m.rol, "naar": nieuwe_rol})
        uid = self.identiteit.zoek_user(m.username)
        if not uid:
            raise PermanentError("Account ontbreekt; eerst join uitvoeren")
        try:
            self._sync_groepen(mid, uid, self.config.groepen_voor(nieuwe_rol), cid)
            self._sync_cognito(mid, m.username, nieuwe_rol, cid)
            self.repo.set_rol(mid, nieuwe_rol)
            self.audit.record(cid, "move_klaar", mid, detail={"rol": nieuwe_rol})
        except LifecycleError as fout:
            self.audit.record(cid, "move_mislukt", mid, resultaat="failed",
                              detail={"fout": type(fout).__name__})
            raise
        return Resultaat(mid, "move", Status.ACTIVE, cid, True)

    def leave(self, mid: int, hard: bool = False) -> Resultaat:
        m = self.repo.get(mid)
        if m.status is Status.OFFBOARDED:
            return Resultaat(mid, "leave", Status.OFFBOARDED, m.correlatie_id or "", False,
                             "al uit dienst")
        cid = uuid.uuid4().hex
        self.repo.transition(
            mid,
            [Status.ACTIVE, Status.PENDING, Status.FAILED, Status.OFFBOARDING],
            Status.OFFBOARDING, cid, fout=None,
        )
        self.audit.record(cid, "leave_gestart", mid, detail={"hard": hard})
        try:
            uid = self.identiteit.zoek_user(m.username)
            if uid:
                for groep, membership in self.identiteit.groepen_van(uid).items():
                    if any(groep.startswith(p) for p in self.config.prefixen):
                        self._retry(self.identiteit.verwijder_lidmaatschap, uid, membership)
                        self.audit.record(cid, "groep_verwijderd", mid,
                                          detail={"groep": groep})
            else:
                self.audit.record(cid, "geen_identity_account", mid)

            cuser = self.cognito.zoek_user(m.username, m.email)
            if cuser:
                self._retry(self.cognito.trek_sessies_in, cuser)
                self.audit.record(cid, "cognito_sessies_ingetrokken", mid)
                self._retry(self.cognito.schakel_uit, cuser)
                self.audit.record(cid, "cognito_uitgeschakeld", mid)
                for groep in list(self.cognito.groepen_van(cuser)):
                    if any(groep.startswith(p) for p in self.config.prefixen):
                        self._retry(self.cognito.verwijder_uit_groep, cuser, groep)
                        self.audit.record(cid, "cognito_groep_verwijderd", mid,
                                          detail={"groep": groep})
            else:
                self.audit.record(cid, "geen_cognito_account", mid)

            if uid:
                try:
                    self._retry(self.identiteit.schakel_uit, uid)
                    self.audit.record(cid, "identity_uitgeschakeld", mid)
                except ManualStepRequired:
                    self.audit.record(cid, "handmatige_consolestap", mid,
                                      detail={"stap": "Identity Center disable"})

            if hard:
                if uid:
                    self._retry(self.identiteit.verwijder_user, uid)
                    self.audit.record(cid, "identity_verwijderd", mid)
                if cuser:
                    self._retry(self.cognito.verwijder_user, cuser)
                    self.audit.record(cid, "cognito_verwijderd", mid)

            self.repo.transition(mid, [Status.OFFBOARDING], Status.OFFBOARDED, cid, fout=None)
            self.audit.record(cid, "leave_klaar", mid)
        except LifecycleError as fout:
            self.repo.transition(mid, [Status.OFFBOARDING], Status.FAILED, cid,
                                 fout=str(fout)[:500])
            self.audit.record(cid, "leave_mislukt", mid, resultaat="failed",
                              detail={"fout": type(fout).__name__})
            raise
        return Resultaat(mid, "leave", Status.OFFBOARDED, cid, True)

    def sync(self) -> dict[str, int]:
        teller = {"join": 0, "leave": 0, "overgeslagen": 0}
        for m in self.repo.all():
            if m.status in (Status.PENDING, Status.ACTIVE):
                self.join(m.id)
                teller["join"] += 1
            elif m.status is Status.OFFBOARDING:
                self.leave(m.id)
                teller["leave"] += 1
            else:
                teller["overgeslagen"] += 1
        return teller

    def setup(self) -> None:
        identiteitsgroepen = {self.config.basisgroep}
        cognito_groepen: set[str] = set()
        for rol in self.config.rollen.values():
            identiteitsgroepen.update(rol.groepen)
            cognito_groepen.update(rol.cognito_groepen)
        for groep in sorted(identiteitsgroepen):
            self._zorg_groep(groep)
        for groep in sorted(cognito_groepen):
            self.cognito.zorg_groep(groep)


# --------------------------------------------------------------------------- demo-data

DEMO = [
    (1001, "Sanne", "de Vries", "IT", "it-beheerder", Status.ACTIVE),
    (1002, "Mohamed", "El Amrani", "Development", "developer", Status.ACTIVE),
    (1003, "Lotte", "Janssen", "HR", "hr-medewerker", Status.ACTIVE),
    (1004, "Daan", "Bakker", "Development", "developer", Status.PENDING),
    (1005, "Priya", "Ramdin", "Finance", "hr-medewerker", Status.PENDING),
    (1006, "Tom", "Hendriks", "Development", "developer", Status.PENDING),
    (1007, "Eva", "van den Berg", "Audit", "auditor", Status.ACTIVE),
]


# --------------------------------------------------------------------------- CLI

def _kleur(code: str, tekst: str) -> str:
    return f"\033[{code}m{tekst}\033[0m" if sys.stdout.isatty() else tekst


def _print_medewerkers(repo: Repository) -> None:
    print(f"{'ID':<5} {'Naam':<22} {'Afdeling':<12} {'Rol':<14} {'Status':<12} E-mail")
    for m in repo.all():
        print(f"{m.id:<5} {m.voornaam + ' ' + m.achternaam:<22} {m.afdeling:<12} "
              f"{m.rol:<14} {m.status.value:<12} {m.email}")


def _print_rollen(config: Config) -> None:
    print(f"{'Rol':<15} {'Identity Center-groepen':<32} {'Cognito-groepen':<22} Applicaties")
    for naam, rol in config.rollen.items():
        print(f"{naam:<15} {', '.join(rol.groepen):<32} "
              f"{', '.join(rol.cognito_groepen):<22} {', '.join(rol.apps)}")


def _service(args: argparse.Namespace) -> LifecycleService:
    data = Path(args.data)
    config = laad_config(Path(args.config))
    repo = Repository(data / "medewerkers.db")
    if args.provider == "aws":
        identiteit = AwsIdentityCenter()
    elif args.provider == "cognito":
        identiteit = AwsCognitoIdentity()
    else:
        identiteit = LokaleIdentiteit(data / "identity.json")
    if args.cognito == "aws":
        cognito = AwsCognito()
    else:
        cognito = LokaleCognito(data / "cognito.json")
    if args.audit == "s3":
        bucket = args.audit_bucket or os.environ.get("CS3_AUDIT_BUCKET", "")
        if not bucket:
            raise ValidationError("--audit s3 vereist --audit-bucket of CS3_AUDIT_BUCKET")
        audit = S3AuditLog(bucket)
    else:
        audit = AuditLog(data / "audit.log")
    return LifecycleService(repo, identiteit, cognito, audit, config)


def _bouw_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CS3 identity lifecycle: join, move en leave volgens het ontwerp.")
    parser.add_argument("--provider", choices=("lokaal", "aws", "cognito"), default="lokaal",
                        help="identity-provider: lokaal, aws (Identity Center) of cognito")
    parser.add_argument("--cognito", choices=("lokaal", "aws"), default="lokaal",
                        help="Cognito-provider (standaard: lokaal)")
    parser.add_argument("--data", default=str(DATA_PAD), help="map voor demo-state")
    parser.add_argument("--config", default=str(ROLLEN_PAD), help="pad naar rollen.json")
    parser.add_argument("--audit", choices=("lokaal", "s3"), default="lokaal",
                        help="audit-log lokaal of in S3")
    parser.add_argument("--audit-bucket", default=os.environ.get("CS3_AUDIT_BUCKET", ""),
                        help="S3-bucket voor --audit s3")
    sub = parser.add_subparsers(dest="commando", required=True)

    sub.add_parser("init-db", help="database met demodata (opnieuw) aanmaken")
    sub.add_parser("lijst", help="medewerkerstabel tonen")
    sub.add_parser("rollen", help="rollenmatrix tonen")
    sub.add_parser("setup", help="groepen in de providers aanmaken")
    sub.add_parser("sync", help="hele tabel verwerken")
    sub.add_parser("doctor", help="read-only controle van de providers")

    p = sub.add_parser("join", help="account en toegang aanmaken")
    p.add_argument("id", type=int)

    p = sub.add_parser("move", help="van rol wisselen")
    p.add_argument("id", type=int)
    p.add_argument("--role", required=True)

    p = sub.add_parser("leave", help="toegang intrekken")
    p.add_argument("id", type=int)
    p.add_argument("--hard", action="store_true", help="account ook verwijderen")

    p = sub.add_parser("show", help="database en providers tonen")
    p.add_argument("id", type=int)

    p = sub.add_parser("audit", help="audit-log tonen")
    p.add_argument("-n", type=int, default=20)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _bouw_parser().parse_args(argv)
    try:
        service = _service(args)
    except LifecycleError as fout:
        print(_kleur("31", f"Fout: {fout}"), file=sys.stderr)
        return 1
    repo = service.repo

    try:
        if args.commando == "init-db":
            repo.reset(DEMO)
            _print_medewerkers(repo)
            print(_kleur("32", "Database aangemaakt met demodata."))
        elif args.commando == "lijst":
            _print_medewerkers(repo)
        elif args.commando == "rollen":
            _print_rollen(service.config)
        elif args.commando == "setup":
            service.setup()
            print(_kleur("32", "Groepen staan klaar."))
        elif args.commando == "join":
            resultaat = service.join(args.id)
            print(_kleur("32", f"join: {resultaat.melding or 'actief'} "
                               f"(correlatie {resultaat.correlatie_id[:8]})"))
        elif args.commando == "move":
            service.move(args.id, args.role)
            print(_kleur("32", f"move: medewerker {args.id} -> {args.role}"))
        elif args.commando == "leave":
            service.leave(args.id, hard=args.hard)
            print(_kleur("32", f"leave: medewerker {args.id} is uit dienst"))
        elif args.commando == "sync":
            print(service.sync())
        elif args.commando == "doctor":
            print(f"Identity provider : {service.identiteit.naam}")
            print(f"Cognito           : {service.cognito.naam}")
            print(f"Audit             : {type(service.audit).__name__}")
            print(f"Rollen            : {', '.join(service.config.rollen)}")
            service.identiteit.zoek_user("__cs3_doctor__")
            print("Identity provider : bereikbaar")
            service.cognito.zoek_user("__cs3_doctor__")
            print("Cognito           : bereikbaar")
            print(_kleur("32", "doctor: OK"))
        elif args.commando == "show":
            m = repo.get(args.id)
            print(f"{m.id} {m.voornaam} {m.achternaam}: rol={m.rol}, status={m.status.value}")
            uid = service.identiteit.zoek_user(m.username)
            if uid:
                print("Identity Center-groepen:", ", ".join(
                    service.identiteit.groepen_van(uid)) or "(geen)")
            else:
                print("Identity Center: geen account")
            print("Cognito-groepen:", ", ".join(
                service.cognito.groepen_van(m.username)) or "(geen)")
        elif args.commando == "audit":
            for regel in service.audit.lees(args.n):
                print(f"{regel['tijd']}  {regel['actie']:<28} "
                      f"{str(regel.get('medewerker_id')):<6} {regel['resultaat']}")
        return 0
    except LifecycleError as fout:
        print(_kleur("31", f"Fout: {fout}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
