"""CS3 self-service portaal.

Een kleine Flask-monoliet met drie lagen:
  * presentatie: templates + CSS;
  * applicatie: routes, RBAC, validatie en audit;
  * data: SQLAlchemy op PostgreSQL (Aurora) of SQLite in tests.

De ALB doet de OIDC-login via Cognito en geeft de gebruiker door in de
headers x-amzn-oidc-accesstoken / x-amzn-oidc-identity. De app vertrouwt die
headers alleen achter de ALB; lokaal kan DEV_AUTH=true gebruikt worden.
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
from sqlalchemy import DateTime, Integer, String, Text, create_engine, func, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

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


class Base(DeclarativeBase):
    pass


class Employee(Base):
    __tablename__ = "portal_employees"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    voornaam: Mapped[str] = mapped_column(String(80))
    achternaam: Mapped[str] = mapped_column(String(80))
    email: Mapped[str] = mapped_column(String(200), unique=True)
    afdeling: Mapped[str] = mapped_column(String(80))
    rol: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="PENDING")
    startdatum: Mapped[str | None] = mapped_column(String(20), nullable=True)
    einddatum: Mapped[str | None] = mapped_column(String(20), nullable=True)
    correlatie_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fout: Mapped[str | None] = mapped_column(Text, nullable=True)
    aangemaakt: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    gewijzigd: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class AuditEvent(Base):
    __tablename__ = "portal_audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    medewerker_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    correlatie_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor: Mapped[str] = mapped_column(String(200))
    actie: Mapped[str] = mapped_column(String(80))
    resultaat: Mapped[str] = mapped_column(String(20), default="ok")
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    tijd: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


def _database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    host = os.environ.get("DB_HOST", "")
    port = os.environ.get("DB_PORT", "5432")
    name = os.environ.get("DB_NAME", "web")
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

    def db() -> Session:
        return Session(engine, expire_on_commit=False)

    def audit(sessie: Session, actie: str, medewerker_id: int | None = None,
              resultaat: str = "ok", detail: dict[str, Any] | None = None,
              correlatie_id: str | None = None) -> None:
        sessie.add(AuditEvent(
            medewerker_id=medewerker_id, correlatie_id=correlatie_id,
            actor=g.user["email"], actie=actie, resultaat=resultaat,
            detail=json.dumps(detail or {}, ensure_ascii=False),
        ))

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

    def employee_json(m: Employee) -> dict[str, Any]:
        return {
            "id": m.id, "voornaam": m.voornaam, "achternaam": m.achternaam,
            "email": m.email, "afdeling": m.afdeling, "rol": m.rol,
            "status": m.status, "startdatum": m.startdatum, "einddatum": m.einddatum,
            "correlatie_id": m.correlatie_id, "fout": m.fout,
            "aangemaakt": m.aangemaakt.isoformat() if m.aangemaakt else None,
        }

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
        return "\n".join(regels) + "\n", 200, {"Content-Type": "text/plain; version=0.0.4"}

    @app.get("/")
    @require("hr", "it", "auditor", "employee")
    def dashboard():
        with db() as sessie:
            counts = {s: sessie.scalar(select(func.count()).select_from(Employee).where(Employee.status == s)) or 0
                      for s in STATUSSEN}
            recent = sessie.scalars(select(Employee).order_by(Employee.gewijzigd.desc()).limit(8)).all()
            audit_rows = sessie.scalars(select(AuditEvent).order_by(AuditEvent.tijd.desc()).limit(8)).all()
        return render_template("dashboard.html", counts=counts, recent=recent,
                               audit_rows=audit_rows, rollen=ROLES, csrf_token=csrf_token())

    @app.route("/employees", methods=["GET", "POST"])
    @require("hr", "it", "auditor")
    def employees():
        if request.method == "POST":
            if g.user["rol"] != "hr":
                abort(403)
            velden = _lees_medewerker(request.form)
            with db() as sessie:
                m = Employee(**velden, status="PENDING", correlatie_id=uuid.uuid4().hex)
                sessie.add(m)
                sessie.flush()
                audit(sessie, "onboarding_aangevraagd", m.id, correlatie_id=m.correlatie_id,
                      detail={"rol": m.rol})
                sessie.commit()
            return redirect(url_for("employee_detail", medewerker_id=m.id), code=303)

        status = request.args.get("status", "").strip()
        rol = request.args.get("role", "").strip()
        q = request.args.get("q", "").strip()
        with db() as sessie:
            stmt = select(Employee).order_by(Employee.gewijzigd.desc())
            if status:
                stmt = stmt.where(Employee.status == status)
            if rol:
                stmt = stmt.where(Employee.rol == rol)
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
                                    .where(AuditEvent.medewerker_id == medewerker_id)
                                    .order_by(AuditEvent.tijd.desc()).limit(50)).all()
        return render_template("employee.html", employee=m, events=events,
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
            m.correlatie_id = uuid.uuid4().hex
            audit(sessie, "offboarding_aangevraagd", m.id, correlatie_id=m.correlatie_id,
                  detail={"einddatum": einddatum})
            sessie.commit()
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
            m.status = "PENDING"
            m.fout = None
            m.gewijzigd = datetime.now(timezone.utc)
            m.correlatie_id = uuid.uuid4().hex
            audit(sessie, "retry_aangevraagd", m.id, correlatie_id=m.correlatie_id)
            sessie.commit()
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
            m = Employee(**velden, status="PENDING", correlatie_id=uuid.uuid4().hex)
            sessie.add(m)
            sessie.flush()
            audit(sessie, "onboarding_aangevraagd", m.id, correlatie_id=m.correlatie_id,
                  detail={"rol": m.rol})
            sessie.commit()
        return jsonify({"job_id": m.correlatie_id, "employee": employee_json(m)}), 202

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
            m.status = "OFFBOARDING"
            m.einddatum = data.get("einddatum") or date.today().isoformat()
            m.gewijzigd = datetime.now(timezone.utc)
            m.correlatie_id = uuid.uuid4().hex
            audit(sessie, "offboarding_aangevraagd", m.id, correlatie_id=m.correlatie_id,
                  detail={"einddatum": m.einddatum})
            sessie.commit()
        return jsonify({"job_id": m.correlatie_id, "employee": employee_json(m)}), 202

    @app.post("/api/v1/employees/<int:medewerker_id>/retry")
    @require("it")
    def api_retry(medewerker_id: int):
        with db() as sessie:
            m = _api_employee(sessie, medewerker_id)
            if m.status != "FAILED":
                abort(409, "Alleen een FAILED-aanvraag kan opnieuw")
            m.status = "PENDING"
            m.fout = None
            m.gewijzigd = datetime.now(timezone.utc)
            m.correlatie_id = uuid.uuid4().hex
            audit(sessie, "retry_aangevraagd", m.id, correlatie_id=m.correlatie_id)
            sessie.commit()
        return jsonify({"job_id": m.correlatie_id}), 202

    @app.get("/api/v1/employees/<int:medewerker_id>/audit")
    @require("hr", "it", "auditor")
    def api_audit(medewerker_id: int):
        with db() as sessie:
            _api_employee(sessie, medewerker_id)
            events = sessie.scalars(select(AuditEvent)
                                    .where(AuditEvent.medewerker_id == medewerker_id)
                                    .order_by(AuditEvent.tijd.desc()).limit(100)).all()
        return jsonify([{"actor": e.actor, "actie": e.actie, "resultaat": e.resultaat,
                         "tijd": e.tijd.isoformat(), "detail": json.loads(e.detail or "{}")}
                        for e in events])

    @app.get("/api/v1/roles")
    @require("hr", "it")
    def api_roles():
        return jsonify(ROLES)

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
    for poging in range(12):
        try:
            Base.metadata.create_all(engine)
            return
        except Exception as exc:  # noqa: BLE001
            laatste = exc
            time.sleep(3)
    raise RuntimeError(f"Database-schema kon niet worden aangemaakt: {laatste}") from laatste


def _seed(engine) -> None:
    with Session(engine) as sessie:
        if sessie.scalar(select(func.count()).select_from(Employee)):
            return
        demo = [
            ("Sanne", "de Vries", "sanne.devries@innovatech.example", "IT", "it-beheerder", "ACTIVE"),
            ("Daan", "Bakker", "daan.bakker@innovatech.example", "Development", "developer", "PENDING"),
            ("Lotte", "Janssen", "lotte.janssen@innovatech.example", "HR", "hr-medewerker", "ACTIVE"),
        ]
        for voornaam, achternaam, email, afdeling, rol, status in demo:
            sessie.add(Employee(voornaam=voornaam, achternaam=achternaam, email=email,
                                afdeling=afdeling, rol=rol, status=status,
                                correlatie_id=uuid.uuid4().hex))
        sessie.commit()


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
