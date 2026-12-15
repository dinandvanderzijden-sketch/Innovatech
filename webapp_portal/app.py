"""CS3 self-service portaal.

Een kleine Flask-monoliet met drie lagen:
  * presentatie: templates + CSS;
  * applicatie: routes, RBAC, validatie en audit;
  * data: SQLAlchemy op PostgreSQL (Aurora HR) of SQLite in tests.

De app doet de OIDC-login via de Cognito-pool uit de CS3 identity-stack en
schrijft aanvragen + outbox-jobs weg. Een EventBridge-regel start de
Step Functions-workflow die de daadwerkelijke provisioning uitvoert.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import time
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timezone
from functools import wraps
from typing import Any, Callable
from urllib.parse import quote_plus

from flask import (Flask, abort, g, jsonify, redirect, render_template, request,
                   session, url_for)
from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Integer, String,
                        Table, Text, Uuid, create_engine, func, select, text)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import (DeclarativeBase, Mapped, Session, mapped_column,
                            relationship)

ROLES = {
    "developer": {
        "label": "Developer",
        "apps": ["VS Code", "Git", "terminal", "container-tools", "interne documentatie"],
        "denied": ["HR-applicatie", "salarisdata"],
    },
    "hr-medewerker": {
        "label": "HR / Finance",
        "apps": ["HR-applicatie", "kantoorpakket", "interne portals"],
        "denied": ["ontwikkeltools", "cloudbeheer"],
    },
    "it-beheerder": {
        "label": "IT-beheerder",
        "apps": ["beheertools", "cloudconsole", "monitoring", "SSM"],
        "denied": ["salarisdata"],
    },
    "auditor": {
        "label": "Auditor",
        "apps": ["alleen-lezen auditdashboard", "rapportages"],
        "denied": ["werkplek", "HR-applicatie schrijven"],
    },
}
STATUSSEN = ["PENDING", "PROVISIONING", "ACTIVE", "FAILED", "OFFBOARDING", "OFFBOARDED"]
JOB_STATUSSEN = ["QUEUED", "RUNNING", "SUCCEEDED", "FAILED"]


class Base(DeclarativeBase):
    pass


role_applications = Table(
    "role_applications",
    Base.metadata,
    Column("role_id", Uuid, ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True),
    Column("application_id", Uuid, ForeignKey("applications.id", ondelete="CASCADE"), primary_key=True),
)


class Role(Base):
    __tablename__ = "roles"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(60), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class Application(Base):
    __tablename__ = "applications"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class Employee(Base):
    __tablename__ = "employees"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    employee_no: Mapped[str | None] = mapped_column(String(40), unique=True, nullable=True)
    voornaam: Mapped[str] = mapped_column("first_name", String(80))
    achternaam: Mapped[str] = mapped_column("last_name", String(80))
    email: Mapped[str] = mapped_column(String(200), unique=True)
    afdeling: Mapped[str] = mapped_column("department", String(80))
    role_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("roles.id"), nullable=False)
    role: Mapped[Role] = relationship(lazy="joined")
    status: Mapped[str] = mapped_column(String(20), default="PENDING")
    startdatum: Mapped[str | None] = mapped_column("start_date", String(20), nullable=True)
    einddatum: Mapped[str | None] = mapped_column("end_date", String(20), nullable=True)
    idp_user_id: Mapped[str | None] = mapped_column("idp_user_id", String(200), nullable=True)
    workspace_id: Mapped[str | None] = mapped_column("workspace_id", String(80), nullable=True)
    correlatie_id: Mapped[str | None] = mapped_column("correlation_id", String(64), nullable=True)
    fout: Mapped[str | None] = mapped_column("error", Text, nullable=True)
    aangemaakt: Mapped[datetime] = mapped_column(
        "created_at", DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    gewijzigd: Mapped[datetime] = mapped_column(
        "updated_at", DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    created_by: Mapped[str] = mapped_column("created_by", String(200), default="system")

    @property
    def rol(self) -> str | None:
        return self.role.name if self.role else None


class ProvisioningJob(Base):
    __tablename__ = "provisioning_jobs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    employee_id: Mapped[int] = mapped_column(Integer, ForeignKey("employees.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(20), default="ONBOARD")
    status: Mapped[str] = mapped_column(String(20), default="QUEUED")
    current_step: Mapped[str | None] = mapped_column(String(60), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    correlation_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    event_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tijd: Mapped[datetime] = mapped_column(
        "occurred_at", DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    actor: Mapped[str] = mapped_column(String(200))
    actie: Mapped[str] = mapped_column("action", String(80))
    entity: Mapped[str] = mapped_column(String(40), default="employee")
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    before: Mapped[str | None] = mapped_column(Text, nullable=True)
    after: Mapped[str | None] = mapped_column(Text, nullable=True)
    correlatie_id: Mapped[str | None] = mapped_column("correlation_id", String(64), nullable=True)
    source_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resultaat: Mapped[str] = mapped_column("result", String(20), default="ok")

    @property
    def detail(self) -> str | None:
        return self.after

    @property
    def medewerker_id(self) -> int | None:
        try:
            return int(self.entity_id) if self.entity_id else None
        except ValueError:
            return None


class ImportBatch(Base):
    __tablename__ = "import_batches"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    source: Mapped[str] = mapped_column(String(60), default="onprem")
    actor: Mapped[str] = mapped_column(String(200))
    employee_count: Mapped[int] = mapped_column(Integer, default=0)
    imported_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, default=0)
    result_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


def _database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    host = os.environ.get("DB_HOST", "")
    port = os.environ.get("DB_PORT", "5432")
    name = os.environ.get("DB_NAME", "hr")
    user = os.environ.get("DB_USER", "")
    password = os.environ.get("DB_PASSWORD", "")
    if not host or not user:
        return "sqlite:///./portal.db"
    return (f"postgresql+psycopg2://{quote_plus(user)}:{quote_plus(password)}"
            f"@{host}:{port}/{name}")


def _jwt_payload(token: str) -> dict[str, Any]:
    try:
        deel = token.split(".")[1]
        deel += "=" * (-len(deel) % 4)
        return json.loads(base64.urlsafe_b64decode(deel))
    except Exception:
        return {}


def _role_for(groups: list[str]) -> str:
    groepen = set(groups or [])
    if groepen & {"portal-beheerder", "ino-platform-admins"}:
        return "it"
    if groepen & {"portal-hr", "ino-hr"}:
        return "hr"
    if groepen & {"portal-auditor", "ino-auditors"}:
        return "auditor"
    return "employee"


def _gebruiker_van_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    groepen = payload.get("cognito:groups", [])
    if isinstance(groepen, str):
        groepen = [groepen]
    email = payload.get("email") or payload.get("username") or ""
    if not email:
        return None
    return {"email": email, "naam": payload.get("name") or email,
            "rol": _role_for(groepen), "groepen": groepen}


def _huidige_gebruiker(dev_auth: bool) -> dict[str, Any] | None:
    if dev_auth:
        rol = os.environ.get("DEV_ROLE", "it")
        return {"email": os.environ.get("DEV_USER", "dev@innovatech.example"),
                "naam": "Dev-gebruiker", "rol": rol, "groepen": [f"portal-{rol}"]}
    if session.get("gebruiker"):
        return session["gebruiker"]
    token = request.headers.get("x-amzn-oidc-accesstoken", "")
    return _gebruiker_van_payload(_jwt_payload(token))


def _exchange_code(domain: str, client_id: str, client_secret: str,
                   redirect_uri: str, code: str) -> dict[str, Any]:
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "code": code,
    }).encode()
    verzoek = urllib.request.Request(
        f"{domain.rstrip('/')}/oauth2/token", data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(verzoek, timeout=15) as antwoord:
        return json.loads(antwoord.read().decode())


def _aws_client(service: str) -> Any:
    import boto3
    from botocore.config import Config
    return boto3.client(
        service,
        region_name=os.environ.get("AWS_REGION", "eu-central-1"),
        config=Config(connect_timeout=2, read_timeout=3, retries={"max_attempts": 1}),
    )


def _publish_event(bus_name: str, detail: dict[str, Any]) -> bool:
    if not bus_name:
        return False
    try:
        client = _aws_client("events")
        antwoord = client.put_events(Entries=[{
            "Source": "cs3.portal",
            "DetailType": "LifecycleRequested",
            "EventBusName": bus_name,
            "Detail": json.dumps(detail, separators=(",", ":")),
        }])
        return int(antwoord.get("FailedEntryCount", 0)) == 0
    except Exception:
        return False


def _spiegel_audit(bucket: str, actor: str, actie: str, medewerker_id: int | None,
                   resultaat: str, detail: dict[str, Any], correlatie_id: str | None) -> None:
    if not bucket:
        return
    try:
        client = _aws_client("s3")
        nu = datetime.now(timezone.utc)
        regel = {
            "tijd": nu.isoformat(timespec="seconds"),
            "correlatie_id": correlatie_id,
            "uitvoerder": actor,
            "actie": actie,
            "medewerker_id": medewerker_id,
            "resultaat": resultaat,
            "detail": detail,
        }
        sleutel = f"audit/{nu:%Y/%m/%d}/{uuid.uuid4().hex}.json"
        client.put_object(Bucket=bucket, Key=sleutel,
                          Body=json.dumps(regel, ensure_ascii=False).encode("utf-8"),
                          ContentType="application/json", ServerSideEncryption="AES256")
    except Exception:
        # De auditregel staat al in Aurora; de S3-spiegel is een aanvulling.
        pass


def create_app(database_url: str | None = None, seed_demo: bool | None = None,
               dev_auth: bool | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
    app.config["CSRF_ENABLED"] = os.environ.get("CSRF_ENABLED", "true").lower() != "false"
    app.config["DEV_AUTH"] = (os.environ.get("DEV_AUTH", "false").lower() == "true") \
        if dev_auth is None else dev_auth
    app.config["COGNITO_DOMAIN"] = os.environ.get("COGNITO_DOMAIN", "").rstrip("/")
    app.config["COGNITO_CLIENT_ID"] = os.environ.get("COGNITO_CLIENT_ID", "")
    app.config["COGNITO_CLIENT_SECRET"] = os.environ.get("COGNITO_CLIENT_SECRET", "")
    app.config["COGNITO_REDIRECT_URI"] = os.environ.get(
        "COGNITO_REDIRECT_URI", "http://localhost:8081/oauth2/idpresponse")
    app.config["EVENT_BUS_NAME"] = os.environ.get("EVENT_BUS_NAME", "")
    app.config["AUDIT_BUCKET"] = os.environ.get("AUDIT_BUCKET", "")
    app.config["IMPORT_API_TOKEN"] = os.environ.get("IMPORT_API_TOKEN", "")

    url = database_url or _database_url()
    engine_kwargs = {"pool_pre_ping": True, "future": True}
    if url.startswith("postgresql"):
        engine_kwargs["connect_args"] = {"connect_timeout": 10}
    engine = create_engine(url, **engine_kwargs)
    _init_schema(engine)
    app.extensions["engine"] = engine

    seed = (os.environ.get("SEED_DEMO", "true").lower() == "true") \
        if seed_demo is None else seed_demo
    if seed:
        _seed(engine)
    _seed_roles(engine)

    def db() -> Session:
        return Session(engine, expire_on_commit=False)

    def audit(sessie: Session, actie: str, medewerker_id: int | None = None,
              resultaat: str = "ok", detail: dict[str, Any] | None = None,
              correlatie_id: str | None = None) -> None:
        sessie.add(AuditEvent(
            entity="employee",
            entity_id=str(medewerker_id) if medewerker_id is not None else None,
            correlatie_id=correlatie_id,
            actor=g.user["email"], actie=actie, resultaat=resultaat,
            after=json.dumps(detail or {}, ensure_ascii=False),
            source_ip=request.remote_addr if request else None,
        ))

    def mirror(actie: str, medewerker_id: int | None, correlatie_id: str | None,
               detail: dict[str, Any] | None = None, resultaat: str = "ok") -> None:
        _spiegel_audit(app.config["AUDIT_BUCKET"], g.user["email"], actie,
                       medewerker_id, resultaat, detail or {}, correlatie_id)

    def publish_job(job: ProvisioningJob, detail: dict[str, Any]) -> bool:
        verstuurd = _publish_event(app.config["EVENT_BUS_NAME"], detail)
        if verstuurd:
            with db() as sessie:
                rij = sessie.get(ProvisioningJob, job.id)
                if rij is not None:
                    rij.event_sent = True
                    sessie.commit()
        return verstuurd

    def maak_job(sessie: Session, medewerker: Employee, kind: str) -> ProvisioningJob:
        correlatie = uuid.uuid4().hex
        job = ProvisioningJob(
            id=uuid.uuid4(), employee_id=medewerker.id, kind=kind,
            status="QUEUED", correlation_id=correlatie, event_sent=False,
        )
        medewerker.correlatie_id = correlatie
        sessie.add(job)
        return job

    def job_detail(job: ProvisioningJob, medewerker_id: int) -> dict[str, Any]:
        return {"employee_id": int(medewerker_id), "job_id": str(job.id),
                "correlation_id": job.correlation_id, "kind": job.kind}

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    @app.before_request
    def _voor_elk_verzoek():
        publiek = ("/healthz", "/readyz", "/metrics", "/api/v1/health",
                   "/login", "/oauth2/idpresponse", "/logout")
        if request.path in publiek or request.path.startswith("/static/"):
            g.user = {"email": "system", "naam": "system", "rol": "system", "groepen": []}
            return
        if request.path.startswith("/api/v1/import/"):
            # De import-API gebruikt een eigen gedeeld token (on-prem koppeling)
            # en is geen gebruikerssessie; de route controleert het token zelf.
            g.user = {"email": "onprem-import", "naam": "on-prem import",
                      "rol": "system", "groepen": []}
            return
        gebruiker = _huidige_gebruiker(bool(app.config["DEV_AUTH"]))
        if gebruiker is None:
            if request.path.startswith("/api/"):
                abort(401)
            return redirect(url_for("login", next=request.full_path))
        g.user = gebruiker
        if request.method == "POST" and app.config["CSRF_ENABLED"]:
            verwacht = session.get("csrf")
            gekregen = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
            if not verwacht or not secrets.compare_digest(verwacht, gekregen or ""):
                abort(400, "CSRF-token ontbreekt of is ongeldig")

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "form-action 'self'; frame-ancestors 'none'",
        )
        return resp

    def require(*rollen: str) -> Callable:
        def decorator(fn: Callable) -> Callable:
            @wraps(fn)
            def wrapper(*args, **kwargs):
                if g.user["rol"] not in rollen:
                    abort(403)
                return fn(*args, **kwargs)
            return wrapper
        return decorator

    def rol_of_abort(sessie: Session, rol_naam: str) -> Role:
        rol = sessie.scalar(select(Role).where(Role.name == rol_naam))
        if rol is None:
            abort(400, "Onbekende rol")
        return rol

    def employee_json(m: Employee) -> dict[str, Any]:
        return {
            "id": m.id, "employee_no": m.employee_no,
            "voornaam": m.voornaam, "achternaam": m.achternaam,
            "email": m.email, "afdeling": m.afdeling, "rol": m.rol,
            "status": m.status, "startdatum": m.startdatum, "einddatum": m.einddatum,
            "idp_user_id": m.idp_user_id, "workspace_id": m.workspace_id,
            "correlatie_id": m.correlatie_id, "fout": m.fout,
            "aangemaakt": m.aangemaakt.isoformat() if m.aangemaakt else None,
        }

    def check_import_token() -> None:
        verwacht = app.config.get("IMPORT_API_TOKEN") or ""
        if not verwacht:
            abort(503, "Import-API is niet geconfigureerd")
        gekregen = request.headers.get("X-Import-Token", "")
        if not gekregen or not secrets.compare_digest(verwacht, gekregen):
            abort(401, "Ongeldig importtoken")

    @app.get("/login")
    def login():
        domain = app.config["COGNITO_DOMAIN"]
        client_id = app.config["COGNITO_CLIENT_ID"]
        if not domain or not client_id:
            abort(500, "Cognito is niet geconfigureerd")
        state = secrets.token_urlsafe(24)
        session["oidc_state"] = state
        volgende = request.args.get("next") or url_for("dashboard")
        if not volgende.startswith("/") or volgende.startswith("//"):
            volgende = url_for("dashboard")
        session["oidc_next"] = volgende
        params = urllib.parse.urlencode({
            "client_id": client_id,
            "response_type": "code",
            "scope": "openid email profile",
            "redirect_uri": app.config["COGNITO_REDIRECT_URI"],
            "state": state,
        })
        return redirect(f"{domain}/oauth2/authorize?{params}")

    @app.get("/oauth2/idpresponse")
    def oauth2_callback():
        if request.args.get("state") != session.get("oidc_state"):
            abort(400, "Ongeldige OIDC-state")
        code = request.args.get("code")
        if not code:
            abort(400, "Geen autorisatiecode ontvangen")
        try:
            tokens = _exchange_code(
                app.config["COGNITO_DOMAIN"], app.config["COGNITO_CLIENT_ID"],
                app.config["COGNITO_CLIENT_SECRET"], app.config["COGNITO_REDIRECT_URI"], code)
            gebruiker = _gebruiker_van_payload(_jwt_payload(tokens.get("id_token", "")))
        except Exception:
            abort(401, "OIDC-login mislukt")
        if gebruiker is None:
            abort(401, "Geen geldige gebruiker in het token")
        session["gebruiker"] = gebruiker
        session.pop("oidc_state", None)
        volgende = session.pop("oidc_next", url_for("dashboard"))
        return redirect(volgende)

    @app.get("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/healthz")
    def healthz():
        return "ok\n", 200, {"Content-Type": "text/plain"}

    @app.get("/readyz")
    def readyz():
        with db() as sessie:
            sessie.execute(text("SELECT 1"))
        return "ready\n", 200, {"Content-Type": "text/plain"}

    @app.get("/metrics")
    def metrics():
        with db() as sessie:
            regels = [f'portal_employees{{status="{s}"}} {sessie.scalar(select(func.count()).select_from(Employee).where(Employee.status == s)) or 0}'
                      for s in STATUSSEN]
            regels.append(f"portal_employees_total {sessie.scalar(select(func.count()).select_from(Employee)) or 0}")
            regels.extend(
                f'portal_jobs{{status="{s}"}} {sessie.scalar(select(func.count()).select_from(ProvisioningJob).where(ProvisioningJob.status == s)) or 0}'
                for s in JOB_STATUSSEN
            )
        return "\n".join(regels) + "\n", 200, {"Content-Type": "text/plain; version=0.0.4"}

    @app.get("/")
    @require("hr", "it", "auditor", "employee")
    def dashboard():
        with db() as sessie:
            counts = {s: sessie.scalar(select(func.count()).select_from(Employee).where(Employee.status == s)) or 0
                      for s in STATUSSEN}
            recent = sessie.scalars(select(Employee).order_by(Employee.gewijzigd.desc()).limit(8)).all()
            audit_rows = sessie.scalars(
                select(AuditEvent).where(AuditEvent.entity == "employee")
                .order_by(AuditEvent.tijd.desc()).limit(8)).all()
            jobs = sessie.scalars(
                select(ProvisioningJob).order_by(ProvisioningJob.created_at.desc()).limit(8)).all()
        return render_template("dashboard.html", counts=counts, recent=recent,
                               audit_rows=audit_rows, jobs=jobs, rollen=ROLES,
                               csrf_token=csrf_token())

    @app.route("/employees", methods=["GET", "POST"])
    @require("hr", "it", "auditor")
    def employees():
        if request.method == "POST":
            if g.user["rol"] != "hr":
                abort(403)
            velden = _lees_medewerker(request.form)
            with db() as sessie:
                rol = rol_of_abort(sessie, velden.pop("rol"))
                m = Employee(**velden, role=rol, status="PENDING", created_by=g.user["email"])
                sessie.add(m)
                sessie.flush()
                job = maak_job(sessie, m, "ONBOARD")
                sessie.flush()
                audit(sessie, "onboarding_aangevraagd", m.id, correlatie_id=job.correlation_id,
                      detail={"rol": rol.name})
                detail = job_detail(job, m.id)
                mid = m.id
                sessie.commit()
            publish_job(job, detail)
            mirror("onboarding_aangevraagd", mid, job.correlation_id, {"rol": rol.name})
            return redirect(url_for("employee_detail", medewerker_id=mid), code=303)

        status = request.args.get("status", "").strip()
        rol = request.args.get("role", "").strip()
        q = request.args.get("q", "").strip()
        with db() as sessie:
            stmt = select(Employee).order_by(Employee.gewijzigd.desc())
            if status:
                stmt = stmt.where(Employee.status == status)
            if rol:
                stmt = stmt.where(Employee.role.has(Role.name == rol))
            if q:
                like = f"%{q}%"
                stmt = stmt.where((Employee.voornaam.ilike(like)) | (Employee.achternaam.ilike(like))
                                  | (Employee.email.ilike(like)))
            rijen = sessie.scalars(stmt).all()
        return render_template("employees.html", employees=rijen, statussen=STATUSSEN,
                               rollen=ROLES, filters={"status": status, "role": rol, "q": q},
                               csrf_token=csrf_token())

    @app.get("/employees/<int:medewerker_id>")
    @require("hr", "it", "auditor")
    def employee_detail(medewerker_id: int):
        with db() as sessie:
            m = sessie.get(Employee, medewerker_id)
            if m is None:
                abort(404)
            events = sessie.scalars(select(AuditEvent)
                                    .where(AuditEvent.entity_id == str(medewerker_id))
                                    .order_by(AuditEvent.tijd.desc()).limit(50)).all()
            jobs = sessie.scalars(select(ProvisioningJob)
                                  .where(ProvisioningJob.employee_id == medewerker_id)
                                  .order_by(ProvisioningJob.created_at.desc()).limit(10)).all()
        return render_template("employee.html", employee=m, events=events, jobs=jobs,
                               rollen=ROLES, csrf_token=csrf_token())

    @app.post("/employees/<int:medewerker_id>/offboard")
    @require("hr")
    def offboard(medewerker_id: int):
        einddatum = request.form.get("einddatum") or date.today().isoformat()
        with db() as sessie:
            m = sessie.get(Employee, medewerker_id)
            if m is None:
                abort(404)
            if m.status == "OFFBOARDED":
                abort(409, "Al uit dienst")
            m.status = "OFFBOARDING"
            m.einddatum = einddatum
            m.gewijzigd = datetime.now(timezone.utc)
            job = maak_job(sessie, m, "OFFBOARD")
            sessie.flush()
            audit(sessie, "offboarding_aangevraagd", m.id, correlatie_id=job.correlation_id,
                  detail={"einddatum": einddatum})
            detail = job_detail(job, m.id)
            cid = job.correlation_id
            sessie.commit()
        publish_job(job, detail)
        mirror("offboarding_aangevraagd", medewerker_id, cid, {"einddatum": einddatum})
        return redirect(url_for("employee_detail", medewerker_id=medewerker_id), code=303)

    @app.post("/employees/<int:medewerker_id>/retry")
    @require("it")
    def retry(medewerker_id: int):
        with db() as sessie:
            m = sessie.get(Employee, medewerker_id)
            if m is None:
                abort(404)
            if m.status != "FAILED":
                abort(409, "Alleen een FAILED-aanvraag kan opnieuw")
            laatste = sessie.scalar(
                select(ProvisioningJob).where(ProvisioningJob.employee_id == medewerker_id)
                .order_by(ProvisioningJob.created_at.desc()).limit(1))
            kind = laatste.kind if laatste is not None else "ONBOARD"
            m.status = "PENDING"
            m.fout = None
            m.gewijzigd = datetime.now(timezone.utc)
            job = maak_job(sessie, m, kind)
            sessie.flush()
            audit(sessie, "retry_aangevraagd", m.id, correlatie_id=job.correlation_id,
                  detail={"kind": kind})
            detail = job_detail(job, m.id)
            cid = job.correlation_id
            sessie.commit()
        publish_job(job, detail)
        mirror("retry_aangevraagd", medewerker_id, cid, {"kind": kind})
        return redirect(url_for("employee_detail", medewerker_id=medewerker_id), code=303)

    @app.get("/roles")
    @require("hr", "it")
    def roles_page():
        return render_template("roles.html", rollen=ROLES)

    # ---------------------------------------------------------------- API
    def _api_employee(sessie: Session, medewerker_id: int) -> Employee:
        m = sessie.get(Employee, medewerker_id)
        if m is None:
            abort(404)
        return m

    @app.get("/api/v1/health")
    def api_health():
        return jsonify({"status": "ok"})

    @app.get("/api/v1/employees")
    @require("hr", "it", "auditor")
    def api_employees():
        with db() as sessie:
            rijen = sessie.scalars(select(Employee).order_by(Employee.id)).all()
        return jsonify([employee_json(m) for m in rijen])

    @app.post("/api/v1/employees")
    @require("hr")
    def api_create_employee():
        data = request.get_json(silent=True) or {}
        velden = _lees_medewerker(data)
        with db() as sessie:
            rol = rol_of_abort(sessie, velden.pop("rol"))
            m = Employee(**velden, role=rol, status="PENDING", created_by=g.user["email"])
            sessie.add(m)
            sessie.flush()
            job = maak_job(sessie, m, "ONBOARD")
            sessie.flush()
            audit(sessie, "onboarding_aangevraagd", m.id, correlatie_id=job.correlation_id,
                  detail={"rol": rol.name})
            detail = job_detail(job, m.id)
            antwoord = {"job_id": str(job.id), "employee": employee_json(m)}
            sessie.commit()
        publish_job(job, detail)
        mirror("onboarding_aangevraagd", m.id, job.correlation_id, {"rol": rol.name})
        return jsonify(antwoord), 202

    @app.get("/api/v1/employees/<int:medewerker_id>")
    @require("hr", "it", "auditor")
    def api_employee(medewerker_id: int):
        with db() as sessie:
            m = _api_employee(sessie, medewerker_id)
        return jsonify(employee_json(m))

    @app.post("/api/v1/employees/<int:medewerker_id>/offboard")
    @require("hr")
    def api_offboard(medewerker_id: int):
        data = request.get_json(silent=True) or {}
        with db() as sessie:
            m = _api_employee(sessie, medewerker_id)
            if m.status == "OFFBOARDED":
                abort(409, "Al uit dienst")
            m.status = "OFFBOARDING"
            m.einddatum = data.get("einddatum") or date.today().isoformat()
            m.gewijzigd = datetime.now(timezone.utc)
            job = maak_job(sessie, m, "OFFBOARD")
            sessie.flush()
            audit(sessie, "offboarding_aangevraagd", m.id, correlatie_id=job.correlation_id,
                  detail={"einddatum": m.einddatum})
            detail = job_detail(job, m.id)
            cid = job.correlation_id
            antwoord = {"job_id": str(job.id), "employee": employee_json(m)}
            sessie.commit()
        publish_job(job, detail)
        mirror("offboarding_aangevraagd", medewerker_id, cid, {"einddatum": m.einddatum})
        return jsonify(antwoord), 202

    @app.post("/api/v1/employees/<int:medewerker_id>/retry")
    @require("it")
    def api_retry(medewerker_id: int):
        with db() as sessie:
            m = _api_employee(sessie, medewerker_id)
            if m.status != "FAILED":
                abort(409, "Alleen een FAILED-aanvraag kan opnieuw")
            laatste = sessie.scalar(
                select(ProvisioningJob).where(ProvisioningJob.employee_id == medewerker_id)
                .order_by(ProvisioningJob.created_at.desc()).limit(1))
            kind = laatste.kind if laatste is not None else "ONBOARD"
            m.status = "PENDING"
            m.fout = None
            m.gewijzigd = datetime.now(timezone.utc)
            job = maak_job(sessie, m, kind)
            sessie.flush()
            audit(sessie, "retry_aangevraagd", m.id, correlatie_id=job.correlation_id,
                  detail={"kind": kind})
            detail = job_detail(job, m.id)
            cid = job.correlation_id
            sessie.commit()
        publish_job(job, detail)
        mirror("retry_aangevraagd", medewerker_id, cid, {"kind": kind})
        return jsonify({"job_id": str(job.id)}), 202

    @app.get("/api/v1/employees/<int:medewerker_id>/audit")
    @require("hr", "it", "auditor")
    def api_audit(medewerker_id: int):
        with db() as sessie:
            _api_employee(sessie, medewerker_id)
            events = sessie.scalars(select(AuditEvent)
                                    .where(AuditEvent.entity_id == str(medewerker_id))
                                    .order_by(AuditEvent.tijd.desc()).limit(100)).all()
        return jsonify([{"actor": e.actor, "actie": e.actie, "resultaat": e.resultaat,
                         "tijd": e.tijd.isoformat(), "correlatie_id": e.correlatie_id,
                         "detail": json.loads(e.after or "{}")}
                        for e in events])

    @app.get("/api/v1/roles")
    @require("hr", "it")
    def api_roles():
        return jsonify(ROLES)

    # ---------------------------------------------------------------- import-API (hybride/on-prem)
    @app.post("/api/v1/import/employees")
    def api_import_employees():
        check_import_token()
        data = request.get_json(silent=True) or {}
        batch_id = str(data.get("batch_id") or "").strip()[:120]
        if not batch_id:
            abort(400, "batch_id is verplicht")
        invoer = data.get("employees")
        if not isinstance(invoer, list) or not invoer or len(invoer) > 200:
            abort(400, "employees moet een niet-lege lijst zijn (maximaal 200)")
        bron = str(data.get("source") or "onprem")[:60]
        schoon = [_lees_medewerker(item if isinstance(item, dict) else {}) for item in invoer]

        with db() as sessie:
            bestaand = sessie.scalar(select(ImportBatch).where(ImportBatch.batch_id == batch_id))
            if bestaand is not None:
                return jsonify({"batch_id": batch_id, "idempotent": True,
                                "resultaat": json.loads(bestaand.result_json or "{}")}), 200

        geimporteerd: list[dict[str, Any]] = []
        overgeslagen: list[dict[str, Any]] = []
        te_publiceren: list[tuple[ProvisioningJob, dict[str, Any]]] = []
        with db() as sessie:
            for velden in schoon:
                rol_naam = velden.pop("rol")
                bestaande_medewerker = sessie.scalar(
                    select(Employee).where(func.lower(Employee.email) == velden["email"].lower()))
                if bestaande_medewerker is not None:
                    overgeslagen.append({"email": velden["email"],
                                         "reden": "bestaat al",
                                         "employee_id": bestaande_medewerker.id})
                    continue
                rol = rol_of_abort(sessie, rol_naam)
                m = Employee(**velden, role=rol, status="PENDING", created_by="onprem-import")
                sessie.add(m)
                sessie.flush()
                job = maak_job(sessie, m, "ONBOARD")
                sessie.flush()
                audit(sessie, "onboarding_aangevraagd", m.id, correlatie_id=job.correlation_id,
                      detail={"rol": rol.name, "bron": "import", "batch_id": batch_id})
                detail = job_detail(job, m.id)
                te_publiceren.append((job, detail))
                geimporteerd.append({"employee_id": m.id, "email": m.email,
                                     "job_id": str(job.id), "correlatie_id": job.correlation_id})
            resultaat = {"batch_id": batch_id, "geimporteerd": geimporteerd,
                         "overgeslagen": overgeslagen,
                         "aantal_geimporteerd": len(geimporteerd),
                         "aantal_overgeslagen": len(overgeslagen)}
            sessie.add(ImportBatch(
                id=uuid.uuid4(), batch_id=batch_id, source=bron, actor=g.user["email"],
                employee_count=len(schoon), imported_count=len(geimporteerd),
                skipped_count=len(overgeslagen),
                result_json=json.dumps(resultaat, ensure_ascii=False)))
            try:
                sessie.commit()
            except IntegrityError:
                sessie.rollback()
                bestaand = sessie.scalar(select(ImportBatch).where(ImportBatch.batch_id == batch_id))
                if bestaand is not None:
                    return jsonify({"batch_id": batch_id, "idempotent": True,
                                    "resultaat": json.loads(bestaand.result_json or "{}")}), 200
                raise

        for job, detail in te_publiceren:
            publish_job(job, detail)
            mirror("onboarding_aangevraagd", detail["employee_id"], job.correlation_id,
                   {"bron": "import", "batch_id": batch_id})
        return jsonify({"batch_id": batch_id, "job_ids": [str(j.id) for j, _ in te_publiceren],
                        "resultaat": resultaat}), 202

    @app.get("/api/v1/import/batches/<batch_id>")
    def api_import_batch(batch_id: str):
        check_import_token()
        with db() as sessie:
            bat = sessie.scalar(select(ImportBatch).where(ImportBatch.batch_id == batch_id))
            if bat is None:
                abort(404)
            antwoord = {
                "batch_id": bat.batch_id, "source": bat.source, "actor": bat.actor,
                "employee_count": bat.employee_count, "imported_count": bat.imported_count,
                "skipped_count": bat.skipped_count,
                "created_at": bat.created_at.isoformat() if bat.created_at else None,
                "resultaat": json.loads(bat.result_json or "{}"),
            }
        return jsonify(antwoord)

    return app


def _lees_medewerker(data: Any) -> dict[str, Any]:
    velden = {
        "voornaam": (data.get("voornaam") or "").strip()[:80],
        "achternaam": (data.get("achternaam") or "").strip()[:80],
        "email": (data.get("email") or "").strip()[:200],
        "afdeling": (data.get("afdeling") or "").strip()[:80],
        "rol": (data.get("rol") or "").strip(),
        "startdatum": (data.get("startdatum") or "").strip()[:20] or None,
    }
    if not velden["voornaam"] or not velden["achternaam"] or "@" not in velden["email"]:
        abort(400, "Voornaam, achternaam en een geldig e-mailadres zijn verplicht")
    if velden["rol"] not in ROLES:
        abort(400, "Onbekende rol")
    return velden


def _init_schema(engine) -> None:
    """Wacht kort op een koude Aurora en maak daarna de tabellen."""
    laatste: Exception | None = None
    for poging in range(30):
        try:
            Base.metadata.create_all(engine)
            return
        except Exception as exc:  # noqa: BLE001
            laatste = exc
            time.sleep(3)
    raise RuntimeError(f"Database-schema kon niet worden aangemaakt: {laatste}") from laatste


def _seed_roles(engine) -> None:
    with Session(engine) as sessie:
        if sessie.scalar(select(func.count()).select_from(Role)):
            return
        for naam, rol in ROLES.items():
            rol_rij = Role(id=uuid.uuid4(), name=naam, description=rol["label"])
            sessie.add(rol_rij)
            sessie.flush()
            for app_naam in rol["apps"]:
                app = sessie.scalar(select(Application).where(Application.name == app_naam))
                if app is None:
                    app = Application(id=uuid.uuid4(), name=app_naam, description="Rolapplicatie")
                    sessie.add(app)
                    sessie.flush()
                sessie.execute(role_applications.insert().values(
                    role_id=rol_rij.id, application_id=app.id))
        sessie.commit()


def _seed(engine) -> None:
    with Session(engine) as sessie:
        if sessie.scalar(select(func.count()).select_from(Employee)):
            return
        _seed_roles(engine)
        rollen = {r.name: r for r in sessie.scalars(select(Role)).all()}
        demo = [
            ("Sanne", "de Vries", "sanne.devries@innovatech.example", "IT", "it-beheerder", "ACTIVE"),
            ("Daan", "Bakker", "daan.bakker@innovatech.example", "Development", "developer", "PENDING"),
            ("Lotte", "Janssen", "lotte.janssen@innovatech.example", "HR", "hr-medewerker", "ACTIVE"),
        ]
        for voornaam, achternaam, email, afdeling, rol, status in demo:
            sessie.add(Employee(voornaam=voornaam, achternaam=achternaam, email=email,
                                afdeling=afdeling, role=rollen[rol], status=status,
                                correlatie_id=uuid.uuid4().hex, created_by="system"))
        sessie.commit()


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
