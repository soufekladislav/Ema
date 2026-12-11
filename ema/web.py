"""EMA V0.1 — Flask application. Server-side authorization for every data path."""
import os
import re
import json
import hashlib
import secrets
from io import BytesIO
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from time import time
from functools import wraps
from pathlib import Path
from email.utils import parseaddr

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

import click
from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for, send_from_directory, send_file
from sqlalchemy import func, select, text, or_, and_, case, inspect
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from .mail_compose import clean_signature, original_reply_quote, outgoing_parts
from .mail_service import MailError, decrypt_password, decrypt_mailbox_credential, encrypt_password, preview_message, download_message_attachment, send_plain, send_composed, validate_recipients, sync_inbox, validate_mail_host, verify_imap_connection, verify_smtp_connection
from .mail_folders import (
    PAGE_SIZE, discover_folders, available_folders, ordered_folders, create_server_folder, decode_modified_utf7,
    fetch_folder_page, special_folder, move_message, move_many_messages,
    append_sent_copy, empty_trash_batch, preview_trash_all, empty_trash_all, is_trash_folder, set_server_flags,
)
from .ai_connection import AssistantError, seal_connector_key, reveal_connector_key, verify_connector_key
from .contact_import import ImportErrorCSV, analyze_contacts, MAX_CSV_BYTES
from .fresh_core_contacts import FreshCoreError, canonical_site, fetch_page, synchronize_source, update_csv_origin
from .schema_upgrade import upgrade_schema
from .ops import code_identity, collect_ops, verify_bearer
from .models import (
    Audit, AIEngineConnection, Base, ChatMessage, Company, Contact, ContactOrigin, CompanyOrigin, FreshCoreSource, MailFolder, Mailbox, MailboxGrant, MailboxView, MailFolderView, MailboxConnectionCheck, MailMessage, MailUserState,
    Membership, Opportunity, Organization, Outbound, OpsIncident, OpsJobRun, OpsDeployment, Project, ProjectGrant,
    Task, User, make_session, now,
)
from .security import Forbidden, mailbox_access, organization_access, project_access
from . import fresh_integration, google_mail
from .mail_search import header_match, search_body

STAGES = ("lead", "qualified", "proposal", "negotiation", "won", "lost")
PROJ_STATES = ("planning", "active", "paused", "completed")
PROJECT_KINDS = ("shop", "campaign", "development", "other")
ORG_ROLES = ("owner", "admin", "member")
PROJECT_ROLES = ("manager", "editor", "viewer")
MIN_LOGIN_PASSWORD_LENGTH = 11


def prague_today():
    """Task due dates are calendar dates in the Czech UI, not UTC instants."""
    return datetime.now(ZoneInfo("Europe/Prague")).date()


def field(name, limit=190):
    return (request.form.get(name) or "").strip()[:limit]


def positive_id(name):
    raw = field(name, 20)
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def required(name, max_len=190):
    value = field(name, max_len)
    if not value:
        abort(400, description=f"Povinné pole: {name}")
    return value


def audit(action, target="", org_id=None):
    g.db.add(Audit(actor_id=g.user.id if g.user else None, organization_id=org_id, action=action[:90], target=str(target)[:150]))


def login_required(fn):
    @wraps(fn)
    def inner(*args, **kwargs):
        if not g.user:
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return inner


def org_required(fn):
    @wraps(fn)
    @login_required
    def inner(org_id, *args, **kwargs):
        try:
            organization_access(g.db, g.user.id, org_id)
        except Forbidden:
            abort(403)
        g.org = g.db.get(Organization, org_id)
        return fn(org_id, *args, **kwargs)
    return inner


def org_admin(fn):
    @wraps(fn)
    @org_required
    def inner(org_id, *args, **kwargs):
        try:
            organization_access(g.db, g.user.id, org_id, admin=True)
        except Forbidden:
            abort(403)
        return fn(org_id, *args, **kwargs)
    return inner


def admin_required(fn):
    @wraps(fn)
    @login_required
    def inner(*args, **kwargs):
        if not g.user.superadmin:
            abort(403)
        return fn(*args, **kwargs)
    return inner


def project_or_403(project_id, *, write=False, admin=False):
    try:
        return project_access(g.db, g.user.id, project_id, write=write, admin=admin)
    except Forbidden:
        abort(403)


def mailbox_or_403(box_id, *, send=False, manage=False):
    try:
        return mailbox_access(g.db, g.user.id, box_id, send=send, manage=manage)
    except Forbidden:
        abort(403)


def base_context():
    """Build project-first navigation from explicit company memberships or project grants."""
    orgs = g.db.scalars(
        select(Organization).join(Membership)
        .where(Membership.user_id == g.user.id, Organization.active.is_(True))
        .order_by(Organization.name)
    ).all() if g.user else []
    grants = g.db.scalars(
        select(Project).join(ProjectGrant).join(Organization, Project.organization_id == Organization.id)
        .where(ProjectGrant.user_id == g.user.id, Organization.active.is_(True))
        .order_by(Project.name)
    ).all() if g.user else []
    org_ids = [org.id for org in orgs]
    grant_ids = [project.id for project in grants]
    visible_projects = g.db.scalars(
        select(Project).join(Organization, Project.organization_id == Organization.id)
        .where(Organization.active.is_(True),
               or_(Project.organization_id.in_(org_ids), Project.id.in_(grant_ids)))
        .order_by(Project.name, Project.id).limit(250)
    ).all() if g.user else []
    # Include member-owned firms even if they have no project yet.
    company_ids = {p.organization_id for p in visible_projects} | set(org_ids)
    org_names = {
        org.id: org.name for org in g.db.scalars(
            select(Organization).where(Organization.id.in_(company_ids))
        ).all()
    } if company_ids else {}
    scope_id = session.get("ema_firm_scope")
    if not isinstance(scope_id, int) or scope_id not in org_ids:
        scope_id = None
    scoped_projects = [p for p in visible_projects if scope_id is None or p.organization_id == scope_id]
    return dict(
        orgs=orgs, grants=grants, accessible_projects=visible_projects,
        scoped_projects=scoped_projects, scope_org_id=scope_id,
        project_org_names=org_names,
        selected_project=getattr(g, "project", None),
        active_org=getattr(g, "org", None), me=g.user
    )


def render(section, **kwargs):
    context = base_context()
    context.update(section=section, stages=STAGES, project_states=PROJ_STATES, **kwargs)
    return render_template("app.html", **context)


def current_scope():
    """A header filter can narrow, never widen, an authorized user's company access."""
    ctx = base_context()
    scope = ctx["scope_org_id"]
    orgs = [o for o in ctx["orgs"] if scope is None or o.id == scope]
    projects = ctx["scoped_projects"]
    return ctx, orgs, projects


def render_hub(section, **kwargs):
    ctx = base_context()
    ctx.update(section=section, **kwargs)
    return render_template("overview.html", **ctx)


def visible_tasks(db, orgs, projects):
    """Company-wide tasks require membership; invited project guests see only their projects."""
    org_ids = [o.id for o in orgs]
    project_ids = [p.id for p in projects]
    if not org_ids and not project_ids:
        return []
    clauses = []
    if org_ids:
        clauses.append(Task.organization_id.in_(org_ids))
    if project_ids:
        clauses.append(Task.project_id.in_(project_ids))
    return db.scalars(select(Task).where(or_(*clauses))
        .order_by(Task.done, Task.due_at.is_(None), Task.due_at.asc(), Task.id.desc()).limit(200)).all()


def visible_mailboxes(db, uid, orgs):
    """Only mailbox permissions, never merely access to the underlying project."""
    org_ids = [o.id for o in orgs]
    if not org_ids:
        return []
    out = []
    for box in db.scalars(select(Mailbox).where(Mailbox.organization_id.in_(org_ids)).order_by(Mailbox.address)).all():
        try:
            mailbox_access(db, uid, box.id)
            out.append(box)
        except Forbidden:
            continue
    return out


def is_imap_read(message):
    return r"\seen" in (message.flags or "").lower()


def user_mail_preferences(db, uid, boxes):
    ids = [b.id for b in boxes]
    if not ids:
        return {}
    return {row.mailbox_id: row for row in db.scalars(
        select(MailboxView).where(MailboxView.user_id == uid, MailboxView.mailbox_id.in_(ids))
    ).all()}


def mailbox_counts(db, uid, boxes):
    """Only locally indexed valid headers; not all remote IMAP messages."""
    ids = [b.id for b in boxes]
    if not ids:
        return {}
    # IMAP is the sole source of truth for Seen/Flagged. Do not let historic
    # personal MailUserState overrides affect unread counters.
    read_value = func.instr(func.lower(MailMessage.flags), r"\seen") > 0
    rows = db.execute(
        select(MailMessage.mailbox_id, func.count(MailMessage.id),
               func.sum(case((read_value, 0), else_=1)))
        .join(MailFolder, MailFolder.id == MailMessage.folder_id)
        .where(MailMessage.mailbox_id.in_(ids), MailFolder.name == "INBOX",
               MailMessage.moved.is_(False),
               MailMessage.uidvalidity == MailFolder.uidvalidity)
        .group_by(MailMessage.mailbox_id)
    ).all()
    return {box_id: (int(unread or 0), int(total or 0)) for box_id, total, unread in rows}


def mail_rows_state(db, uid, messages):
    """IMAP FLAGS are authoritative across EMA, Roundcube and other clients."""
    return {
        msg.id: {
            "read": is_imap_read(msg),
            "starred": r"\flagged" in (msg.flags or "").lower().split(),
        } for msg in messages
    }


def get_mail_user_state(db, uid, mail_id):
    row = db.scalar(select(MailUserState).where(
        MailUserState.user_id == uid, MailUserState.mail_id == mail_id))
    if row is None:
        row = MailUserState(user_id=uid, mail_id=mail_id)
        db.add(row)
    return row


def create_app(test_config=None):
    app = Flask(__name__, template_folder="../templates", static_folder="../static")
    config = {
        "SECRET_KEY": os.getenv("SECRET_KEY"),
        "DATABASE_URL": os.getenv("DATABASE_URL"),
        "MAIL_ENCRYPTION_KEY": os.getenv("MAIL_ENCRYPTION_KEY", ""),
        "SESSION_COOKIE_SECURE": os.getenv("EMA_HTTPS", "1") != "0",
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "PERMANENT_SESSION_LIFETIME": timedelta(hours=12),
        "MAX_CONTENT_LENGTH": MAX_CSV_BYTES + 512 * 1024,
        "EMA_FRESH_CHAT_ENABLED": os.getenv("EMA_FRESH_CHAT_ENABLED", "0") == "1",
        "EMA_FRESH_CHAT_USER_IDS": os.getenv("EMA_FRESH_CHAT_USER_IDS", ""),
        "EMA_FRESH_CHAT_HOST_ORIGIN": os.getenv("EMA_FRESH_CHAT_HOST_ORIGIN", ""),
        "EMA_FRESH_CHAT_SECRET": os.getenv("EMA_FRESH_CHAT_SECRET", ""),
        "EMA_FRESH_WORK_SECRET": os.getenv("EMA_FRESH_WORK_SECRET", ""),
        "EMA_AI_ENGINE_BASE_URL": os.getenv("EMA_AI_ENGINE_BASE_URL", "https://aiengine.freshcrackers.cz"),
        "EMA_AI_ENGINE_API_KEY": os.getenv("EMA_AI_ENGINE_API_KEY", ""),
        "EMA_AI_ALLOWED_EMAILS": os.getenv("EMA_AI_ALLOWED_EMAILS", ""),
        "EMA_OPS_MANIFEST_TOKEN_SHA256": os.getenv("EMA_OPS_MANIFEST_TOKEN_SHA256", ""),
    }
    if test_config:
        config.update(test_config)
    app.config.update(config)
    if not app.secret_key or not app.config["DATABASE_URL"]:
        raise RuntimeError("Nastavte SECRET_KEY a DATABASE_URL; žádné default produkční heslo není povoleno")
    engine, SessionLocal = make_session(app.config["DATABASE_URL"])
    app.extensions["ema_engine"] = engine
    app.register_blueprint(fresh_integration.bp)
    from .fresh_feedback import register_flask
    register_flask(app,'ema',lambda: {'id':g.user.id,'name':g.user.name,'admin':g.user.superadmin} if g.user else None,csrf_kind='ema')

    @app.before_request
    def before():
        g.db = SessionLocal()
        uid = session.get("uid")
        g.user = g.db.get(User, uid) if isinstance(uid, int) else None
        if g.user and not g.user.active:
            session.clear()
            g.user = None
        session.setdefault("csrf", secrets.token_urlsafe(24))
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.endpoint not in fresh_integration.SERVICE_ENDPOINTS:
            token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not token or not secrets.compare_digest(str(token), str(session["csrf"])):
                abort(400, description="Neplatný CSRF token")

    @app.teardown_request
    def teardown(error=None):
        if hasattr(g, "db"):
            if error:
                g.db.rollback()
            g.db.close()

    @app.context_processor
    def csrf_context():
        return dict(csrf_token=lambda: session.get("csrf", ""), new_nonce=lambda: secrets.token_urlsafe(24),
                    fresh_chat_pilot=lambda: fresh_integration.enabled(g.user))

    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers["X-Frame-Options"] = "DENY"
        # Remote email images are only possible in the isolated HTML preview
        # after explicit click, never in the default mail display.
        # Email iframe has its OWN restrictive CSP and only enables images on
        # user opt-in. Parent mail page permits HTTPS for that isolated iframe.
        images = ("'self' data: https:" if request.endpoint in ("mail_hub", "mail_quick_preview")
                  or request.endpoint == "mail_detail" and request.args.get("images") == "1" else
                  "'self' data: https://www.freshcrackers.cz")
        # A sandboxed iframe with srcdoc inherits the embedder's CSP.
        # Mail HTML is already sanitized and separately sandboxed, but the
        # mail page must allow inline CSS for the email's table/column styles
        # to render. Keep the exception limited to read-only mail views:
        # no script permission is added and all other EMA pages stay strict.
        mail_inline_css = request.endpoint in ("mail_hub", "mail_detail")
        style_sources = ("'self' https://fonts.googleapis.com" +
                         (" 'unsafe-inline'" if mail_inline_css else ""))
        chat_origin = " https://chat.freshcrackers.cz" if fresh_integration.enabled(g.user) else ""
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'" + chat_origin + "; "
            "style-src " + style_sources + "; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src " + images + chat_origin + "; frame-src 'self' about:" + chat_origin + "; "
            "worker-src 'self'; manifest-src 'self'; "
            "object-src 'none'; frame-ancestors 'none'; form-action 'self'; base-uri 'self'"
        )
        resp.headers["Cache-Control"] = ("public, max-age=3600" if request.path.startswith("/static/") else "no-store")
        return resp

    def record_mail_incident(category):
        # A separate transaction: telemetry must not commit or roll back user work.
        # Only fixed codes, no addresses, query text, provider error or credentials.
        try:
            with SessionLocal() as db:
                if inspect(db.get_bind()).has_table("ops_incidents"):
                    db.add(OpsIncident(request_id=secrets.token_hex(12),
                                       endpoint=(request.endpoint or "unknown")[:90],
                                       category=category))
                    db.commit()
        except Exception:
            app.logger.warning("EMA operational incident could not be recorded: %s", category)

    @app.errorhandler(Exception)
    def record_unhandled_exception(exc):
        from werkzeug.exceptions import HTTPException
        if isinstance(exc, HTTPException):
            return exc
        if app.testing:
            raise exc
        incident_id = secrets.token_hex(12)
        endpoint = (request.endpoint or "unknown")[:90]
        app.logger.exception("EMA incident id=%s endpoint=%s", incident_id, endpoint)
        try:
            g.db.rollback()
            if inspect(g.db.get_bind()).has_table("ops_incidents"):
                g.db.add(OpsIncident(request_id=incident_id, endpoint=endpoint,
                                     category="unexpected_error"))
                g.db.commit()
        except Exception:
            g.db.rollback()
        return ("Interní chyba aplikace. ID incidentu: " + incident_id, 500,
                {"Content-Type": "text/plain; charset=utf-8",
                 "Cache-Control": "no-store"})

    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(400)
    def simple_error(err):
        return (f"{getattr(err, 'code', 400)} — {getattr(err, 'description', 'Chyba požadavku')}", getattr(err, "code", 400), {"Content-Type": "text/plain; charset=utf-8"})

    @app.get("/manifest.webmanifest")
    def pwa_manifest():
        resp = send_from_directory(app.static_folder, "manifest.webmanifest",
                                   mimetype="application/manifest+json")
        # Installed PWA should see renamed app metadata promptly on next launch.
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp

    @app.get("/service-worker.js")
    def pwa_worker():
        resp = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
        resp.headers["Service-Worker-Allowed"] = "/"
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.route("/health")
    def health():
        g.db.execute(text("SELECT 1"))
        return {"service": "ema", "status": "ok"}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("home"))
        if request.method == "POST":
            email = field("email").lower()
            user = g.db.scalar(select(User).where(User.email == email))
            if user and user.active and check_password_hash(user.password_hash, request.form.get("password") or ""):
                pending=session.get("ema_central_link")
                session.clear()
                session["csrf"] = secrets.token_urlsafe(24)
                session["uid"] = user.id
                session.permanent = True
                if isinstance(pending,dict) and pending.get("expires",0)>time():
                    session["ema_central_link"]=pending
                    return redirect(url_for("fresh_key_central"),code=303)
                return redirect(url_for("home"))
            flash("Přihlášení se nezdařilo", "error")
        return render_template("login.html")

    @app.post("/logout")
    @login_required
    def logout():
        fresh_integration.revoke(g.db, g.user.id, session.get("fresh_chat_group"))
        session.clear()
        return redirect(url_for("login"))

    def engine_connection():
        if not inspect(g.db.get_bind()).has_table("ai_engine_connections"):
            return None
        return g.db.get(AIEngineConnection, 1)

    def active_engine_key():
        row = engine_connection()
        if row is not None:
            return reveal_connector_key(row, app.config["MAIL_ENCRYPTION_KEY"])
        allowed = {v.strip().lower() for v in app.config["EMA_AI_ALLOWED_EMAILS"].split(",") if v.strip()}
        if app.config["EMA_AI_ENGINE_API_KEY"] and g.user.email.lower() in allowed:
            return app.config["EMA_AI_ENGINE_API_KEY"]
        raise AssistantError("Fresh AI Engine není ověřený v Superadminu.")

    @app.route("/")
    @login_required
    def home():
        # One conversational workspace with optional project context; never cross project ACLs.
        raw_project = request.args.get("project")
        selected = None
        if raw_project is not None:
            if not raw_project.isdigit() or int(raw_project) < 1:
                abort(400, description="Neplatný projekt")
            selected = project_or_403(int(raw_project))
            g.project = selected
            if g.db.scalar(select(Membership.id).where(
                Membership.organization_id == selected.organization_id,
                Membership.user_id == g.user.id)):
                g.org = g.db.get(Organization, selected.organization_id)
        ctx, scope_orgs, scoped_projects = current_scope()
        visible = ctx["accessible_projects"]
        reminders = [t for t in visible_tasks(g.db, scope_orgs, scoped_projects) if not t.done][:8]
        reminder_editable_ids = set()
        for task in reminders:
            try:
                if task.project_id:
                    project_access(g.db, g.user.id, task.project_id, write=True)
                else:
                    organization_access(g.db, g.user.id, task.organization_id, write=True)
                reminder_editable_ids.add(task.id)
            except Forbidden:
                continue
        return render("home", projects=scoped_projects, selected_project=selected,
                      reminders=reminders, reminder_editable_ids=reminder_editable_ids,
                      reminder_projects={p.id: p.name for p in visible},
                      today=prague_today(),
                      is_first_setup=not bool(ctx["orgs"]))

    @app.post("/account/scope")
    @login_required
    def set_firm_scope():
        firm = positive_id("firm")
        if firm:
            try:
                organization_access(g.db, g.user.id, firm)
            except Forbidden:
                abort(403)
            session["ema_firm_scope"] = firm
        else:
            session.pop("ema_firm_scope", None)
        destination = field("next", 200)
        if not destination.startswith("/") or destination.startswith("//") or "\\" in destination:
            destination = "/"
        return redirect(destination)

    @app.get("/projects")
    @login_required
    def project_hub():
        ctx, orgs, projects = current_scope()
        ids = [p.id for p in projects]
        rows = g.db.execute(select(
            Task.project_id, func.count(Task.id),
            func.sum(case((Task.done.is_(False), 1), else_=0))
        ).where(Task.project_id.in_(ids)).group_by(Task.project_id)).all() if ids else []
        project_task_stats = {pid: {"total": total, "open": opened or 0}
                              for pid, total, opened in rows}
        return render_hub("projects", projects=projects, eligible_orgs=orgs,
                          project_task_stats=project_task_stats)

    def writable_mail_projects(box):
        try:
            mailbox_access(g.db, g.user.id, box.id, manage=True)
        except Forbidden:
            return False, []
        projects = []
        for candidate in base_context()["accessible_projects"]:
            try:
                project_access(g.db, g.user.id, candidate.id, write=True)
                projects.append(candidate)
            except Forbidden:
                continue
        return True, projects

    @app.get("/mail")
    @login_required
    def mail_hub():
        ctx, orgs, projects = current_scope()
        boxes = visible_mailboxes(g.db, g.user.id, orgs)
        prefs = user_mail_preferences(g.db, g.user.id, boxes)
        # Saved per-user order is authoritative, including the first position.
        # Unpositioned/newly granted mailboxes come after all saved positions.
        boxes.sort(key=lambda b: (
            0 if b.id in prefs and prefs[b.id].position > 0 else 1,
            prefs[b.id].position if b.id in prefs and prefs[b.id].position > 0 else 0,
            b.label.casefold(), b.id,
        ))
        ids = [box.id for box in boxes]
        raw_box = request.args.get("box")
        if raw_box is not None and (not raw_box.isdigit() or int(raw_box) not in ids):
            abort(403)
        box_id = int(raw_box) if raw_box else None
        selected = next((box for box in boxes if box.id == box_id), None)
        selected_folder = None
        folder_rows = []
        if selected:
            folder_rows = ordered_folders(g.db, selected, g.user.id)
            if not folder_rows:
                g.db.add(MailFolder(mailbox_id=selected.id, name="INBOX"))
                g.db.commit()
                folder_rows = ordered_folders(g.db, selected, g.user.id)
            raw_folder = request.args.get("folder")
            if raw_folder and (not raw_folder.isdigit() or int(raw_folder) not in {f.id for f in folder_rows}):
                abort(403)
            folder_id = int(raw_folder) if raw_folder else None
            selected_folder = (next((f for f in folder_rows if f.id == folder_id), None)
                               if folder_id else
                               next((f for f in folder_rows if f.name == "INBOX"), folder_rows[0]))
            query = select(MailMessage).join(MailFolder, MailMessage.folder_id == MailFolder.id).where(
                MailMessage.mailbox_id == selected.id,
                MailMessage.folder_id == selected_folder.id,
                MailMessage.uidvalidity == MailFolder.uidvalidity,
                MailMessage.moved.is_(False),
            ).order_by(MailMessage.uid.desc(), MailMessage.id.desc())
        else:
            included = [b.id for b in boxes if b.id not in prefs or prefs[b.id].included]
            query = select(MailMessage).join(MailFolder, MailMessage.folder_id == MailFolder.id).where(
                MailMessage.mailbox_id.in_(included), MailFolder.name == "INBOX",
                MailMessage.uidvalidity == MailFolder.uidvalidity,
                MailMessage.moved.is_(False),
            ).order_by(MailMessage.sent_at.is_(None), MailMessage.sent_at.desc(), MailMessage.id.desc())
        search_q = request.args.get("q","").strip()
        if len(search_q)>160 or any(ord(c)<32 or ord(c)==127 for c in search_q):
            abort(400)
        search_warnings, search_count = [], 0
        search_meta = {}
        all_folders = request.args.get("scope") == "all"
        search_page = request.args.get("page",1,type=int)
        if search_page < 1 or search_page > 10000:
            abort(400)
        if len(search_q)>=2:
            search_boxes = [selected] if selected else [b for b in boxes if b.id not in prefs or prefs[b.id].included]
            clauses, search_warnings = search_body(g.db, search_boxes, app.config["MAIL_ENCRYPTION_KEY"], search_q,
                folder_id=selected_folder.id if selected_folder else None, all_folders=all_folders)
            search_meta=g.db.info.get("mail_search",{})
            if search_warnings:
                record_mail_incident("mail_search_partial")
            if all_folders and "allowed" in search_meta:
                folder_scope=MailFolder.id.in_(search_meta["allowed"])
            elif selected_folder:
                folder_scope=MailFolder.id==selected_folder.id
            else:
                folder_scope=MailFolder.name=="INBOX"
            fallback=and_(header_match(search_q),MailFolder.id.not_in(search_meta.get("verified",[])))
            conditions = (MailMessage.mailbox_id.in_([b.id for b in search_boxes]),
                          MailFolder.mailbox_id == MailMessage.mailbox_id,
                          MailMessage.uidvalidity == MailFolder.uidvalidity,
                          MailMessage.moved.is_(False), folder_scope,
                          or_(fallback, *clauses))
            query = select(MailMessage).join(MailFolder,MailMessage.folder_id==MailFolder.id).where(*conditions).order_by(
                MailMessage.sent_at.is_(None),MailMessage.sent_at.desc(),MailMessage.id.desc())
            search_count=g.db.scalar(select(func.count(MailMessage.id)).join(MailFolder,MailMessage.folder_id==MailFolder.id).where(*conditions)) or 0
            messages=g.db.scalars(query.offset((search_page-1)*PAGE_SIZE).limit(PAGE_SIZE+1)).all()
        else:
            search_q=""
            messages = g.db.scalars(query.limit(PAGE_SIZE + 1)).all()
        initial_has_more = len(messages) > PAGE_SIZE
        messages = messages[:PAGE_SIZE]
        syncable_ids = set()
        for box in boxes:
            try:
                mailbox_access(g.db, g.user.id, box.id, manage=True)
                syncable_ids.add(box.id)
            except Forbidden:
                continue
        return render_hub(
            "mail", boxes=boxes, mail_rows=messages, selected_box=selected,
            selected_folder=selected_folder, imap_folders=folder_rows,
            folder_names={f.id: decode_modified_utf7(f.name) for f in folder_rows},
            box_lookup={box.id: box for box in boxes}, syncable_ids=syncable_ids,
            view_prefs=prefs, indexed_counts=mailbox_counts(g.db, g.user.id, boxes),
            mail_state=mail_rows_state(g.db, g.user.id, messages),
            result_folder_names={f.id:decode_modified_utf7(f.name) for f in g.db.scalars(
                select(MailFolder).where(MailFolder.id.in_({m.folder_id for m in messages})))},
            combined_count=len([b for b in boxes if b.id not in prefs or prefs[b.id].included]),
            initial_has_more=initial_has_more, search_q=search_q, search_page=search_page,
            search_count=search_count, search_warnings=search_warnings, search_meta=search_meta,
            all_folders=all_folders,
            initial_cursor=min((m.uid for m in messages), default=None),
            can_move_ids=syncable_ids,
            is_trash_folder=bool(selected and selected_folder and
                                 is_trash_folder(selected_folder)),
        )

    @app.post("/mail/search")
    @login_required
    def mail_search():
        """Fast suggestions from indexed sender, recipient and subject headers."""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("q", ""), str):
            abort(400)
        q = payload.get("q", "").strip()
        if len(q) > 160:
            abort(400)
        _, orgs, _ = current_scope()
        boxes = visible_mailboxes(g.db, g.user.id, orgs)
        lookup = {b.id: b for b in boxes}
        selected = payload.get("box")
        if selected is not None:
            if type(selected) is not int or selected not in lookup:
                abort(403)
            ids = [selected]
        else:
            prefs = user_mail_preferences(g.db, g.user.id, boxes)
            ids = [b.id for b in boxes if b.id not in prefs or prefs[b.id].included]
        if len(q) < 2:
            return {"results": [], "has_more": False}, 200, {"Cache-Control": "no-store"}
        folder_id=payload.get("folder")
        if folder_id is not None:
            if type(folder_id) is not int:
                abort(400)
            folder=g.db.get(MailFolder,folder_id)
            if not folder or folder.mailbox_id not in ids:
                abort(403)
        if payload.get("scope")=="all":
            allowed=[f.id for f in g.db.scalars(select(MailFolder).where(MailFolder.mailbox_id.in_(ids))) if not is_trash_folder(f)]
            folder_scope=MailFolder.id.in_(allowed)
        else:
            folder_scope=MailFolder.id==folder_id if folder_id is not None else MailFolder.name=="INBOX"
        query = (select(MailMessage, MailFolder.name)
                 .join(MailFolder, MailMessage.folder_id == MailFolder.id)
                 .where(MailMessage.mailbox_id.in_(ids),
                        MailFolder.mailbox_id == MailMessage.mailbox_id,
                        MailMessage.uidvalidity == MailFolder.uidvalidity,
                        MailMessage.moved.is_(False), folder_scope,
                        header_match(q))
                 .order_by(MailMessage.sent_at.is_(None), MailMessage.sent_at.desc(),
                           MailMessage.id.desc()).limit(31))
        rows = g.db.execute(query).all()
        results = [{"sender": m.sender, "subject": m.subject or "(bez předmětu)",
                    "date": m.sent_at.strftime("%d.%m.%Y %H:%M") if m.sent_at else "",
                    "mailbox": lookup[m.mailbox_id].label,
                    "folder": decode_modified_utf7(folder),
                    "url": url_for("mail_detail", org_id=lookup[m.mailbox_id].organization_id,
                                   message_id=m.id, folder=m.folder_id)}
                   for m, folder in rows[:30]]
        return {"results": results, "has_more": len(rows) > 30}, 200, {"Cache-Control": "no-store"}

    @app.post("/mail/<int:box_id>/page")
    @login_required
    def mail_folder_page(box_id):
        """Fetch one newest/older 50-mail IMAP page on demand; no bodies or attachments."""
        box = mailbox_or_403(box_id)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        payload = request.get_json(silent=True) or {}
        raw_folder = payload.get("folder_id")
        cursor = payload.get("before_uid")
        if not isinstance(raw_folder, int) or isinstance(raw_folder, bool):
            abort(400, description="Neplatná složka")
        if cursor is not None and (not isinstance(cursor, int) or isinstance(cursor, bool) or cursor <= 0):
            abort(400, description="Neplatný kurzor")
        folder = g.db.get(MailFolder, raw_folder)
        if folder is None or folder.mailbox_id != box.id:
            abort(403)
        try:
            page = fetch_folder_page(g.db, box, app.config["MAIL_ENCRYPTION_KEY"],
                                     folder, before_uid=cursor, limit=PAGE_SIZE)
        except MailError as ex:
            return {"error": str(ex)}, 422
        rows = g.db.scalars(select(MailMessage).where(
            MailMessage.folder_id == folder.id, MailMessage.uidvalidity == page["uidvalidity"],
            MailMessage.uid.in_(page["uids"]), MailMessage.moved.is_(False))
            .order_by(MailMessage.uid.desc())).all() if page["uids"] else []
        state = mail_rows_state(g.db, g.user.id, rows)
        try:
            mailbox_access(g.db, g.user.id, box_id, manage=True)
            can_move = True
        except Forbidden:
            can_move = False
        folder_names = {f.id: decode_modified_utf7(f.name) for f in available_folders(g.db, box)}
        return {
            "html": render_template("_mail_rows.html", mail_rows=rows, mail_state=state,
                                    box_lookup={box.id: box}, selected_box=box,
                                    selected_folder=folder, can_move_ids={box.id} if can_move else set()),
            "has_more": page["has_more"], "next_cursor": page["cursor"],
            "folders": [{"id": f.id, "name": folder_names[f.id]} for f in available_folders(g.db, box)],
            "server_total": page["server_total"],
            "server_inbox_total": box.server_message_count if box.server_counts_at else None,
            "server_unread": box.server_unread_count if box.server_counts_at else None,
            "indexed_count": list(mailbox_counts(g.db, g.user.id, [box]).get(box.id, (0, 0))),
        }

    @app.post("/mail/<int:box_id>/refresh-50")
    @login_required
    def mail_refresh_50(box_id):
        """Manual fallback for users with JavaScript disabled."""
        box = mailbox_or_403(box_id, manage=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        folder_id = positive_id("folder_id")
        folder = g.db.get(MailFolder, folder_id) if folder_id else None
        if folder is None or folder.mailbox_id != box.id:
            abort(403)
        try:
            info = fetch_folder_page(g.db, box, app.config["MAIL_ENCRYPTION_KEY"],
                                     folder, limit=PAGE_SIZE)
            flash(f"Načteno posledních {len(info['uids'])} zpráv ze složky.", "success")
        except MailError as ex:
            flash(str(ex), "error")
        return redirect(url_for("mail_hub", box=box.id, folder=folder.id))


    @app.post("/mail/aggregate/sync-one")
    @login_required
    def mail_aggregate_sync_one():
        """Fetch one included mailbox's latest 50 INBOX headers. Never bulk-load bodies."""
        _, orgs, _ = current_scope()
        boxes = visible_mailboxes(g.db, g.user.id, orgs)
        prefs = user_mail_preferences(g.db, g.user.id, boxes)
        payload = request.get_json(silent=True) or {}
        raw_box = payload.get("box_id")
        if not isinstance(raw_box, int) or isinstance(raw_box, bool):
            abort(400)
        box = next((b for b in boxes if b.id == raw_box and
                    (b.id not in prefs or prefs[b.id].included)), None)
        if box is None:
            abort(403)
        folder = g.db.scalar(select(MailFolder).where(
            MailFolder.mailbox_id == box.id, MailFolder.name == "INBOX"))
        if folder is None:
            folder = MailFolder(mailbox_id=box.id, name="INBOX")
            g.db.add(folder)
            g.db.flush()
        try:
            page = fetch_folder_page(g.db, box, app.config["MAIL_ENCRYPTION_KEY"],
                                     folder, limit=PAGE_SIZE)
        except MailError as ex:
            return {"error": str(ex), "box_id": box.id}, 422
        unread, indexed = mailbox_counts(g.db, g.user.id, [box]).get(box.id, (0, 0))
        return {"box_id": box.id, "unread": unread, "indexed": indexed,
                "server_total": page["server_total"], "server_unread":page.get("server_unread"),
                "removed_ids":page.get("removed_ids",[]),"refreshed": len(page["uids"])}

    @app.get("/mail/aggregate/page")
    @login_required
    def mail_aggregate_page():
        ctx, orgs, _ = current_scope()
        boxes = visible_mailboxes(g.db, g.user.id, orgs)
        prefs = user_mail_preferences(g.db, g.user.id, boxes)
        included = [b.id for b in boxes if b.id not in prefs or prefs[b.id].included]
        try:
            offset = int(request.args.get("offset", "0"))
        except ValueError:
            abort(400)
        if offset < 0 or offset > 10000:
            abort(400)
        query = (select(MailMessage)
                 .join(MailFolder, MailMessage.folder_id == MailFolder.id)
                 .where(MailMessage.mailbox_id.in_(included), MailFolder.name == "INBOX",
                        MailMessage.moved.is_(False),
                        MailMessage.uidvalidity == MailFolder.uidvalidity)
                 .order_by(MailMessage.sent_at.is_(None), MailMessage.sent_at.desc(),
                           MailMessage.id.desc()))
        rows = g.db.scalars(query.offset(offset).limit(PAGE_SIZE + 1)).all()
        has_more = len(rows) > PAGE_SIZE
        rows = rows[:PAGE_SIZE]
        permitted = set()
        for box in boxes:
            try:
                mailbox_access(g.db, g.user.id, box.id, manage=True)
                permitted.add(box.id)
            except Forbidden:
                continue
        return {"html": render_template("_mail_rows.html", mail_rows=rows,
                                        box_lookup={b.id: b for b in boxes},
                                        mail_state=mail_rows_state(g.db, g.user.id, rows),
                                        selected_box=None, selected_folder=None, can_move_ids=permitted),
                "has_more": has_more, "next_offset": offset + len(rows)}


    @app.post("/mail/<int:box_id>/folders/create")
    @login_required
    def mail_create_folder(box_id):
        box = mailbox_or_403(box_id, manage=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        parent_id = positive_id("parent_folder_id")
        if field("parent_folder_id") and not parent_id:
            abort(400)
        parent = g.db.get(MailFolder, parent_id) if parent_id else None
        if parent_id and (not parent or parent.mailbox_id != box.id):
            abort(403)
        try:
            folder = create_server_folder(g.db, box, app.config["MAIL_ENCRYPTION_KEY"],
                                          field("name", 90), parent=parent)
            if folder:
                audit("mail.folder.create", f"box={box.id},folder={folder.id}", box.organization_id)
                g.db.commit()
                flash("Nová složka byla vytvořena na IMAP serveru.", "success")
                return redirect(url_for("mail_hub", box=box.id, folder=folder.id))
            flash("Server složku vytvořil, obnov prosím její seznam.", "error")
        except MailError as ex:
            flash(str(ex), "error")
        return redirect(url_for("mail_hub", box=box.id))

    @app.post("/mail/<int:box_id>/folders/order")
    @login_required
    def mail_folder_order(box_id):
        box = mailbox_or_403(box_id)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        if not inspect(g.db.get_bind()).has_table("mail_folder_views"):
            return {"error": "Po aktualizaci aplikace je nutné spustit upgrade-db."}, 409
        payload = request.get_json(silent=True)
        ids = payload.get("ids") if isinstance(payload, dict) else None
        folders = available_folders(g.db, box)
        valid = {f.id for f in folders}
        if (not isinstance(ids, list) or len(ids) != len(valid) or
                any(type(i) is not int for i in ids) or len(set(ids)) != len(ids) or
                set(ids) != valid):
            abort(400, description="Pořadí musí obsahovat pouze všechny složky vybrané schránky.")
        existing = {v.folder_id: v for v in g.db.scalars(
            select(MailFolderView).where(MailFolderView.user_id == g.user.id,
                                         MailFolderView.mailbox_id == box.id)).all()}
        for position, fid in enumerate(ids, 1):
            if fid in existing:
                existing[fid].position = position
            else:
                g.db.add(MailFolderView(user_id=g.user.id, mailbox_id=box.id,
                                        folder_id=fid, position=position))
        audit("mail.folder.order", f"box={box.id},count={len(ids)}", box.organization_id)
        g.db.commit()
        return {"ok": True, "ids": ids}

    @app.post("/mail/<int:box_id>/folders/refresh")
    @login_required
    def mail_refresh_folders(box_id):
        box = mailbox_or_403(box_id)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
            count = discover_folders(g.db, box, app.config["MAIL_ENCRYPTION_KEY"])
            flash(f"Načteno {count} složek přímo z IMAP serveru.", "success")
        except Forbidden:
            abort(403)
        except MailError as ex:
            flash(str(ex), "error")
        return redirect(url_for("mail_hub", box=box_id))

    @app.get("/mail/<int:mail_id>/move/confirm")
    @login_required
    def confirm_mail_move(mail_id):
        msg = g.db.get(MailMessage, mail_id)
        if not msg or msg.moved:
            abort(404)
        box = mailbox_or_403(msg.mailbox_id, manage=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        action = request.args.get("action")
        if action not in ("archive", "trash"):
            abort(400)
        target = special_folder(g.db, box, action)
        return render("mail-move-confirm", message=msg, selected_box=box,
                      mail_action=action, target=target,
                      target_label=decode_modified_utf7(target.name) if target else None)

    @app.post("/mail/<int:mail_id>/move")
    @login_required
    def execute_mail_move(mail_id):
        msg = g.db.get(MailMessage, mail_id)
        if not msg or msg.moved:
            abort(404)
        box = mailbox_or_403(msg.mailbox_id, manage=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        action = field("action", 20)
        if action not in ("archive", "trash") or field("confirm", 8) != "yes":
            abort(400)
        try:
            target = move_message(g.db, box, app.config["MAIL_ENCRYPTION_KEY"], msg, action)
            audit("mail.move", f"mail={mail_id},folder={target.id},action={action}", box.organization_id)
            g.db.commit()
            pending = g.db.info.get("ema_move_mode") == "copy-pending-cleanup"
            flash(f"Zpráva přesunuta do složky {decode_modified_utf7(target.name)}. " +
                  ("Původní zpráva je zatím na serveru jen označená ke smazání (\\Deleted), "
                   "může být šedá v Roundcube. Nedojde k mazání cizích zpráv." if pending
                   else "Původní zpráva byla na serveru bezpečně odstraněna, případně přesunuta."),
                  "error" if pending else "success")
        except MailError as ex:
            flash(str(ex), "error")
        return redirect(url_for("mail_hub", box=box.id, folder=msg.folder_id))


    @app.post("/mail/<int:box_id>/trash/prepare")
    @login_required
    def mail_prepare_trash(box_id):
        """Read-only IMAP preview before any irreversible full-folder cleanup."""
        box = mailbox_or_403(box_id, manage=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        folder_id = positive_id("folder_id")
        folder = g.db.get(MailFolder, folder_id) if folder_id else None
        if not folder or folder.mailbox_id != box.id:
            abort(403)
        session.pop("ema_trash_prepared", None)
        try:
            snapshot = preview_trash_all(g.db, box, app.config["MAIL_ENCRYPTION_KEY"], folder)
        except MailError as ex:
            flash(str(ex), "error")
            return redirect(url_for("mail_hub", box=box.id, folder=folder.id))
        nonce = secrets.token_urlsafe(20)
        session["ema_trash_prepared"] = {
            "uid": g.user.id, "box": box.id, "folder": folder.id,
            "snapshot": snapshot, "nonce": nonce, "expires": int(time()) + 300,
        }
        return render_template("trash_confirm.html", **base_context(), section="mail",
                               box=box, folder=folder, snapshot=snapshot, nonce=nonce)

    @app.post("/mail/<int:box_id>/trash/empty")
    @login_required
    def mail_empty_trash(box_id):
        box = mailbox_or_403(box_id, manage=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        folder_id = positive_id("folder_id")
        folder = g.db.get(MailFolder, folder_id) if folder_id else None
        if not folder or folder.mailbox_id != box.id:
            abort(403)
        prepared = session.pop("ema_trash_prepared", None)
        if (not isinstance(prepared, dict) or
                prepared.get("uid") != g.user.id or
                prepared.get("box") != box.id or prepared.get("folder") != folder.id or
                prepared.get("expires", 0) < int(time()) or
                field("confirmation", 40) != "permanently-delete-whole-trash" or
                field("acknowledge", 10) != "yes" or
                field("trash_phrase", 30) != "SMAZAT KOŠ" or
                not secrets.compare_digest(str(prepared.get("nonce", "")), field("nonce", 80))):
            abort(400, description="Potvrzení vysypání Koše chybí nebo vypršelo.")
        # Consume session permission BEFORE remote IMAP; never auto-retry after uncertainty.
        try:
            deleted = empty_trash_all(g.db, box, app.config["MAIL_ENCRYPTION_KEY"],
                                      folder, prepared["snapshot"])
            audit("mail.trash.empty_all", f"box={box.id},folder={folder.id},count={deleted}",
                  box.organization_id)
            g.db.commit()
            flash(f"Server potvrdil vyprázdnění Koše: {deleted} zpráv.", "success")
        except MailError as ex:
            flash(str(ex), "error")
        return redirect(url_for("mail_hub", box=box.id, folder=folder.id))

    @app.get("/mail/<int:mail_id>/quick")
    @login_required
    def mail_quick_preview(mail_id):
        msg = g.db.get(MailMessage, mail_id)
        if msg is None or msg.moved:
            abort(404)
        box = mailbox_or_403(msg.mailbox_id)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        folder = g.db.get(MailFolder, msg.folder_id)
        if folder is None or folder.mailbox_id != box.id or folder.uidvalidity != msg.uidvalidity:
            abort(404)
        show_images = request.args.get("images") == "1"
        try:
            preview = preview_message(box, msg, app.config["MAIL_ENCRYPTION_KEY"],
                                      folder_name=folder.name, show_images=show_images)
            # Opening marks \Seen on IMAP; read-only mailbox grants do not
            # silently mutate someone else's mailbox.
            confirmed_read = is_imap_read(msg)
            flag_warning = ""
            try:
                mailbox_access(g.db, g.user.id, box.id, manage=True)
                if not confirmed_read:
                    set_server_flags(g.db, box, app.config["MAIL_ENCRYPTION_KEY"], [msg], "read")
                confirmed_read = is_imap_read(msg)
            except Forbidden:
                flag_warning = "Pouze čtení: příznak zůstal beze změny."
            except MailError as ex:
                flag_warning = str(ex)
            can_link, link_projects = writable_mail_projects(box)
            content = render_template("_mail_quick_preview.html", message=msg, box=box,
                                      preview=preview, show_images=show_images,
                                      flag_warning=flag_warning, can_link=can_link, projects=link_projects,
                                      project_org_names=base_context()["project_org_names"])
            return {"html": content, "read": confirmed_read, "warning": flag_warning}
        except MailError as ex:
            record_mail_incident("mail_preview_failed")
            return {"error": str(ex)}, 422

    @app.get("/mail/<int:mail_id>/attachment/<int:part_index>")
    @login_required
    def mail_attachment_download(mail_id, part_index):
        """Download exactly one attachment; no SQL, disk or cache persistence."""
        msg = g.db.get(MailMessage, mail_id)
        if not msg or msg.moved:
            abort(404)
        box = mailbox_or_403(msg.mailbox_id)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        folder = g.db.get(MailFolder, msg.folder_id)
        if not folder or folder.mailbox_id != box.id or folder.uidvalidity != msg.uidvalidity:
            abort(404)
        try:
            filename, content_type, data = download_message_attachment(
                box, msg, app.config["MAIL_ENCRYPTION_KEY"], part_index,
                folder_name=folder.name)
        except (IndexError, ValueError):
            abort(404)
        except MailError as ex:
            abort(422, description=str(ex))
        response = send_file(BytesIO(data), mimetype="application/octet-stream",
                             as_attachment=True, download_name=filename,
                             max_age=0)
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response


    @app.get("/mail/<int:mail_id>/folders")
    @login_required
    def mail_move_targets(mail_id):
        msg = g.db.get(MailMessage, mail_id)
        if not msg or msg.moved:
            abort(404)
        box = mailbox_or_403(msg.mailbox_id, manage=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        # Refresh server LIST on demand, including folders of mailboxes that
        # have not yet been opened individually from the combined inbox.
        try:
            discover_folders(g.db, box, app.config["MAIL_ENCRYPTION_KEY"])
        except MailError as ex:
            return {"error": str(ex)}, 422
        rows = g.db.scalars(select(MailFolder).where(
            MailFolder.mailbox_id == box.id).order_by(MailFolder.name)).all()
        targets = [{"id": folder.id, "name": decode_modified_utf7(folder.name)}
                   for folder in rows if folder.id != msg.folder_id and
                   r"\noselect" not in (folder.special_use or "").lower()]
        result = {"mailbox_id": box.id, "folders": targets}
        response = app.make_response(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.post("/mail/<int:mail_id>/quick-move")
    @login_required
    def mail_quick_move(mail_id):
        msg = g.db.get(MailMessage, mail_id)
        if msg is None or msg.moved:
            abort(404)
        box = mailbox_or_403(msg.mailbox_id, manage=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        action = field("action", 20)
        if action not in ("trash", "archive", "move"):
            abort(400)
        folder_id = positive_id("target_folder_id") if action == "move" else None
        if action == "move":
            destination = g.db.get(MailFolder, folder_id) if folder_id else None
            if not destination or destination.mailbox_id != box.id:
                abort(400, description="Cílová složka musí být ve stejné schránce")
        json_mode = request.headers.get("Accept") == "application/json"
        try:
            kw = {"target_folder_id": folder_id} if action == "move" else {}
            target = move_message(g.db, box, app.config["MAIL_ENCRYPTION_KEY"],
                                  msg, action, **kw)
            audit("mail.move", f"mail={mail_id},target={target.id},action={action}", box.organization_id)
            g.db.commit()
            pending = g.db.info.get("ema_move_mode") == "copy-pending-cleanup"
            summary = "Zpráva přesunuta do serverové složky " + decode_modified_utf7(target.name)
            if pending:
                summary += ("; originál zůstává označený \Deleted. Server nepovolil "
                            "bezpečný cílený výmaz; zkontrolujte jej v Roundcube.")
            if json_mode:
                return {"ok": True, "message": summary, "pending_cleanup": pending}
            flash(summary, "error" if pending else "success")
        except MailError as ex:
            if json_mode:
                return {"ok": False, "error": str(ex)}, 409
            flash(str(ex), "error")
        q=field("search_q",160)
        if q:
            sb,sf=positive_id("search_box"),positive_id("search_folder")
            return redirect(url_for("mail_hub",q=q,box=sb,folder=sf if sb else None,scope="all" if field("search_scope",10)=="all" else None))
        return redirect(url_for("mail_hub", box=box.id, folder=msg.folder_id))

    @app.post("/mail/bulk")
    @login_required
    def bulk_mail_action():
        action = field("action", 20)
        if action not in ("trash", "archive", "move", "read", "unread", "star", "unstar"):
            abort(400)
        raw = request.form.getlist("mail_ids")
        if not raw or len(raw) > 50 or any(not x.isdigit() or int(x) <= 0 for x in raw):
            flash("Vyber 1–50 zpráv v jednom kroku.", "error")
            return redirect(url_for("mail_hub"))
        msg_ids = list(dict.fromkeys(int(x) for x in raw))
        if len(msg_ids) != len(raw):
            abort(400)
        messages = g.db.scalars(select(MailMessage).where(MailMessage.id.in_(msg_ids))).all()
        if len(messages) != len(msg_ids) or any(m.moved for m in messages):
            abort(400, description="Některá zpráva již byla přesunuta")
        authorized = {}
        for msg in messages:
            box = mailbox_or_403(msg.mailbox_id, manage=True)
            try:
                organization_access(g.db, g.user.id, box.organization_id)
            except Forbidden:
                abort(403)
            authorized[msg.id] = box
        folder_id = positive_id("target_folder_id") if action == "move" else None
        if action == "move":
            if not folder_id:
                abort(400)
            destination = g.db.get(MailFolder, folder_id)
            if not destination or any(m.mailbox_id != destination.mailbox_id for m in messages):
                abort(400, description="Nelze přesouvat mezi různými poštovními schránkami")
        groups = {}
        for msg in messages:
            groups.setdefault((msg.mailbox_id, msg.folder_id), []).append(msg)
        done, failed, skipped, reasons, pending_cleanup = 0, 0, 0, [], []
        for (box_id, source_id), batch in groups.items():
            box = authorized[batch[0].id]
            try:
                if action in ("read", "unread", "star", "unstar"):
                    done += set_server_flags(g.db, box, app.config["MAIL_ENCRYPTION_KEY"],
                                             batch, action)
                    audit("mail.bulk_flags", f"box={box_id},action={action},count={len(batch)}",
                          box.organization_id)
                else:
                    destination = g.db.get(MailFolder,folder_id) if action=="move" else special_folder(g.db,box,action)
                    if destination and destination.id==source_id:
                        skipped+=len(batch)
                        continue
                    kw = {"target_folder_id": folder_id} if action == "move" else {}
                    target = move_many_messages(g.db, box, app.config["MAIL_ENCRYPTION_KEY"],
                                                batch, action, **kw)
                    audit("mail.bulk_move", f"box={box_id},target={target.id},count={len(batch)}",
                          box.organization_id)
                    done += len(batch)
                    if g.db.info.get("ema_move_mode") == "copy-pending-cleanup":
                        pending_cleanup.append(box.label)
                g.db.commit()
            except MailError as ex:
                failed += len(batch)
                reasons.append(f"{box.label}: {ex}")
                # Never retry an uncertain remote write automatically.
        detail = " " + " | ".join(reasons[:3]) if reasons else ""
        if pending_cleanup:
            detail += (" Originály mohou zůstat označené \Deleted na serveru: "
                       + ", ".join(pending_cleanup[:3]))
        if skipped:
            detail+=f" {skipped} zpráv již je v cílové složce; nebyly měněny."
        if failed:
            record_mail_incident("mail_bulk_action_unconfirmed")
        flash(f"Server potvrdil {done} změn, {failed} nepotvrzeno." + detail,
              "error" if failed else "warning" if pending_cleanup else "success")
        q=field("search_q",160)
        box_id,source_folder=positive_id("search_box"),positive_id("search_folder")
        scope="all" if field("search_scope",10)=="all" else None
        return redirect(url_for("mail_hub",q=q or None,box=box_id,folder=source_folder if box_id else None,scope=scope))

    @app.get("/mail/compose")
    @login_required
    def compose_mail():
        ctx, orgs, _ = current_scope()
        boxes = visible_mailboxes(g.db, g.user.id, orgs)
        can_send = []
        for box in boxes:
            try:
                mailbox_access(g.db, g.user.id, box.id, send=True)
                can_send.append(box)
            except Forbidden:
                continue
        reply_id = request.args.get("reply_id", type=int)
        forward_id = request.args.get("forward_id", type=int)
        if reply_id and forward_id:
            abort(400)
        source_id = reply_id or forward_id
        source = g.db.get(MailMessage, source_id) if source_id else None
        if source_id and (source is None or source.moved):
            abort(404)
        if source:
            src_box = mailbox_or_403(source.mailbox_id, send=True)
            try:
                organization_access(g.db, g.user.id, src_box.organization_id)
            except Forbidden:
                abort(403)
            if not any(b.id == src_box.id for b in can_send):
                abort(403)
            active_box = src_box
        else:
            chosen = request.args.get("box", type=int)
            active_box = next((b for b in can_send if b.id == chosen), can_send[0] if can_send else None)
        subject, recipient, content = "", "", ""
        if source:
            subject = source.subject or ""
            if reply_id:
                subject = subject if subject.lower().startswith("re:") else "Re: " + subject
                recipient = parseaddr(source.sender or "")[1]
            else:
                subject = subject if subject.lower().startswith("fw:") else "Fw: " + subject
                content = ("\n\n--- Přeposlaný e-mail ---\n"
                           "Od: " + (source.sender or "") + "\n"
                           "Předmět: " + (source.subject or "") + "\n"
                           "Obsah otevři v původní zprávě; přílohy se nepřikládají automaticky.")
        quote_preview, quote_error = "", ""
        if reply_id and source:
            source_folder = g.db.get(MailFolder, source.folder_id)
            if not source_folder or source_folder.mailbox_id != active_box.id:
                abort(404)
            try:
                quote_preview = original_reply_quote(
                    active_box, source, app.config["MAIL_ENCRYPTION_KEY"],
                    source_folder.name)
            except MailError as exc:
                quote_error = str(exc)
        return render_hub("compose", send_boxes=can_send, active_box=active_box,
                          recipient=recipient, subject=subject, draft_content=content,
                          source_message=source, reply_id=reply_id,
                          signature_preview=clean_signature(active_box.signature_html or "")
                          if active_box else "",
                          reply_quote_preview=quote_preview,
                          reply_quote_error=quote_error,
                          csrf_nonce=secrets.token_urlsafe(24))

    @app.get("/mail/contacts/suggest")
    @login_required
    def mail_contact_suggest():
        box_id = request.args.get("box", type=int)
        if not box_id:
            abort(400)
        box = mailbox_or_403(box_id, send=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        query = (request.args.get("q") or "").strip()[:80]
        if len(query) < 2:
            return {"contacts": []}
        rows = g.db.scalars(select(Contact).where(
            Contact.organization_id == box.organization_id,
            Contact.email != "",
            or_(Contact.name.ilike("%" + query + "%"), Contact.email.ilike("%" + query + "%"))
        ).order_by(Contact.name).limit(12)).all()
        return {"contacts": [{"name": row.name, "email": row.email} for row in rows]}

    @app.post("/mail/compose/send")
    @login_required
    def mail_compose_send():
        box_id = positive_id("box_id")
        if not box_id:
            abort(400)
        box = mailbox_or_403(box_id, send=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        nonce = required("nonce", 80)
        to, cc, bcc = field("to", 1500), field("cc", 1500), field("bcc", 1500)
        subject, body = required("subject", 500), required("body", 100000)
        reply_id = positive_id("reply_id")
        message_id, original_quote = None, ""
        if reply_id:
            src = g.db.get(MailMessage, reply_id)
            if not src or src.mailbox_id != box.id or src.moved:
                abort(403)
            source_folder = g.db.get(MailFolder, src.folder_id)
            if not source_folder or source_folder.mailbox_id != box.id:
                abort(403)
            message_id = src.message_id or None
            # Mandatory server-origin quote; on failure do NOT send an
            # incomplete reply and do NOT create an idempotency row.
            try:
                original_quote = original_reply_quote(
                    box, src, app.config["MAIL_ENCRYPTION_KEY"], source_folder.name)
            except MailError as exc:
                flash("Původní zprávu nelze bezpečně připojit: " + str(exc),
                      "error")
                return render_hub("compose", send_boxes=[box], active_box=box,
                                  recipient=to, subject=subject, draft_content=body,
                                  source_message=src, reply_id=reply_id,
                                  signature_preview=clean_signature(box.signature_html or ""),
                                  reply_quote_error=str(exc),
                                  csrf_nonce=secrets.token_urlsafe(24)), 422
        if g.db.scalar(select(Outbound.id).where(Outbound.nonce == nonce)):
            flash("Pokus o odeslání již existuje. Zkontroluj Odeslané před opakováním.", "error")
            return redirect(url_for("mail_hub", box=box.id))
        try:
            validate_recipients(to, cc, bcc)
        except MailError as ex:
            # SMTP never started and no idempotency row was created; allow correction.
            flash(str(ex) + " Zpráva nebyla odeslána, opravte adresu.", "error")
            return render_hub("compose", send_boxes=[box], active_box=box,
                              recipient=to, subject=subject, draft_content=body,
                              cc_prefill=cc, bcc_prefill=bcc,
                              source_message=src if reply_id else None, reply_id=reply_id,
                              signature_preview=clean_signature(box.signature_html or ""),
                              reply_quote_preview=original_quote,
                              csrf_nonce=secrets.token_urlsafe(24)), 422
        # Validate final MIME text BEFORE the Outbound idempotency row or SMTP.
        # A too-long automatic signature/quote must not become a false
        # "uncertain send" requiring investigation of a message never sent.
        try:
            outgoing_parts(body, box.signature_html or "", original_quote)
        except (MailError, ValueError) as ex:
            flash("Zpráva nebyla odeslána: " + str(ex), "error")
            return render_hub("compose", send_boxes=[box], active_box=box,
                              recipient=to, subject=subject, draft_content=body,
                              cc_prefill=cc, bcc_prefill=bcc,
                              source_message=src if reply_id else None, reply_id=reply_id,
                              signature_preview=clean_signature(box.signature_html or ""),
                              reply_quote_preview=original_quote,
                              csrf_nonce=secrets.token_urlsafe(24)), 422
        if request.content_length and request.content_length > 11_000_000:
            abort(413)
        attached = []
        for upload in request.files.getlist("attachments"):
            if not upload or not upload.filename:
                continue
            chunk = upload.read(6_000_001)
            if len(chunk) > 6_000_000 or len(attached) >= 4:
                abort(400, description="Nejvýše 4 přílohy a 6 MB na soubor")
            attached.append((upload.filename, chunk))
        # Do not store body/attachments in MariaDB; record idempotency BEFORE SMTP.
        record = Outbound(nonce=nonce, mailbox_id=box.id, author_id=g.user.id,
                          recipient=to[:500], subject=subject, state="sending")
        g.db.add(record)
        audit("mail.compose.request", nonce, box.organization_id)
        try:
            g.db.commit()
        except IntegrityError:
            g.db.rollback()
            flash("Odeslání již bylo zahájeno. Před opakováním zkontroluj Odeslané.", "error")
            return redirect(url_for("mail_hub", box=box.id))
        try:
            sent_bytes = send_composed(box, app.config["MAIL_ENCRYPTION_KEY"], to, cc, bcc,
                                       subject, body, reply_message_id=message_id,
                                       attachments=attached,
                                       signature_html=box.signature_html or "",
                                       quoted_original=original_quote)
        except MailError as ex:
            record.state = "uncertain"
            audit("mail.compose.uncertain", nonce, box.organization_id)
            g.db.commit()
            flash(str(ex) + " Ověř doručení u adresáta; neodesílej automaticky znovu.", "error")
            return redirect(url_for("mail_hub", box=box.id))
        # SMTP succeeded. Commit that fact BEFORE attempting IMAP APPEND.
        record.state, record.sent_at = "sent", now()
        audit("mail.compose.sent", nonce, box.organization_id)
        g.db.commit()
        try:
            sent_folder = append_sent_copy(g.db, box, app.config["MAIL_ENCRYPTION_KEY"], sent_bytes)
            flash("SMTP zprávu přijalo a kopie je v " + decode_modified_utf7(sent_folder.name) + ".", "success")
        except MailError as ex:
            record.state = "sent_no_copy"
            audit("mail.compose.sent_without_copy", nonce, box.organization_id)
            g.db.commit()
            flash("Zpráva byla odeslána přes SMTP, ale kopie se neuložila do Odeslaných: " +
                  str(ex) + ". Zprávu znovu NEODESÍLEJ.", "error")
        return redirect(url_for("mail_hub", box=box.id))

    @app.post("/mail/order")
    @login_required
    def reorder_mailboxes():
        ctx, orgs, _ = current_scope()
        boxes = visible_mailboxes(g.db, g.user.id, orgs)
        allowed = {box.id for box in boxes}
        values = request.get_json(silent=True)
        order = values.get("ids") if isinstance(values, dict) else None
        if not isinstance(order, list) or len(order) != len(allowed) or any(
            not isinstance(v, int) or isinstance(v, bool) for v in order
        ) or set(order) != allowed:
            abort(400, description="Neplatné pořadí schránek")
        prefs = user_mail_preferences(g.db, g.user.id, boxes)
        for pos, box_id in enumerate(order, 1):
            item = prefs.get(box_id)
            if item is None:
                item = MailboxView(user_id=g.user.id, mailbox_id=box_id)
                g.db.add(item)
            item.position = pos
        g.db.commit()
        return {"ok": True, "ids": order}

    @app.post("/mail/<int:box_id>/include")
    @login_required
    def toggle_mailbox_inclusion(box_id):
        box = mailbox_or_403(box_id)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        item = g.db.scalar(select(MailboxView).where(
            MailboxView.user_id == g.user.id, MailboxView.mailbox_id == box_id))
        if item is None:
            item = MailboxView(user_id=g.user.id, mailbox_id=box_id, included=False)
            g.db.add(item)
        else:
            item.included = not item.included
        g.db.commit()
        return redirect(url_for("mail_hub"))

    @app.post("/mail/<int:mail_id>/state")
    @login_required
    def set_mail_state(mail_id):
        msg = g.db.get(MailMessage, mail_id)
        if msg is None or msg.moved:
            abort(404)
        box = mailbox_or_403(msg.mailbox_id, manage=True)
        try:
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        action = field("action", 20)
        if action not in ("read", "unread", "star", "unstar"):
            abort(400)
        json_mode = request.headers.get("Accept") == "application/json"
        try:
            set_server_flags(g.db, box, app.config["MAIL_ENCRYPTION_KEY"], [msg], action)
            audit("mail.flags", f"mail={mail_id},action={action}", box.organization_id)
            g.db.commit()
            if json_mode:
                return {"ok": True, "read": is_imap_read(msg),
                        "starred": r"\flagged" in (msg.flags or "").lower().split()}
            flash("Změna příznaku potvrzena na IMAP serveru.", "success")
        except MailError as ex:
            if json_mode:
                return {"ok": False, "error": str(ex)}, 409
            flash(str(ex), "error")
        if field("return_to", 20) == "detail" and action != "unread":
            return redirect(url_for("mail_detail", org_id=box.organization_id, message_id=mail_id))
        folder_id = positive_id("folder")
        folder = g.db.get(MailFolder, folder_id) if folder_id else None
        if folder and folder.mailbox_id != box.id:
            folder_id = None
        return redirect(
            url_for("mail_hub", box=box.id, folder=folder_id)
            if field("box", 20) else url_for("mail_hub")
        )

    @app.post("/mail/<int:box_id>/sync")
    @login_required
    def sync_mail_hub(box_id):
        """One explicit bounded IMAP read; accessible from the main global inbox."""
        try:
            box = mailbox_access(g.db, g.user.id, box_id, manage=True)
            organization_access(g.db, g.user.id, box.organization_id)
        except Forbidden:
            abort(403)
        try:
            count = sync_inbox(g.db, box, app.config["MAIL_ENCRYPTION_KEY"], limit=10)
            flash(
                f"Schránka {box.address}: načteno {count} nových zpráv (pouze hlavičky)."
                if count else
                f"Schránka {box.address}: připojení proběhlo, ale nebyly nalezeny nové zprávy.",
                "success"
            )
        except MailError as ex:
            flash(f"Schránka {box.address}: {str(ex)}", "error")
        return redirect(url_for("mail_hub", box=box.id))

    def crm_schema_ready():
        inspector = inspect(g.db.get_bind())
        return inspector.has_table("contact_origins") and inspector.has_table("fresh_core_sources")

    def crm_email_review_ids(contacts):
        flagged = set()
        for c in contacts:
            try:
                metadata = json.loads(c.metadata_json or "{}")
                if isinstance(metadata, dict):
                    fields = metadata.get("fields") or {}
                    if isinstance(fields, dict) and fields.get("email_stav") == "neovereny":
                        flagged.add(c.id)
            except (TypeError, ValueError):
                continue
        return flagged

    @app.get("/database")
    @login_required
    def database_hub():
        ctx, orgs, projects = current_scope()
        ids = [org.id for org in orgs]
        if not crm_schema_ready():
            companies = g.db.scalars(select(Company).where(
                Company.organization_id.in_(ids)).limit(250)).all() if ids else []
            contacts = g.db.scalars(select(Contact).where(
                Contact.organization_id.in_(ids)).order_by(Contact.name, Contact.id)
                .limit(51)).all() if ids else []
            has_next = len(contacts) > 50
            contacts = contacts[:50]
            total_contacts = g.db.scalar(select(func.count(Contact.id)).where(
                Contact.organization_id.in_(ids))) if ids else 0
            return render_hub("database", companies=companies, contacts=contacts,
                              eligible_orgs=orgs, crm_sources=[], crm_admin_org_ids=set(),
                              crm_contact_origins={}, crm_sites=[], crm_query="",
                              crm_kind="", crm_site="", crm_selected_org="",
                              crm_page=1, crm_has_next=has_next, crm_upgrade_required=True,
                              crm_email_review_ids=crm_email_review_ids(contacts),
                              crm_stats={"total": total_contacts or 0, "users": 0,
                                         "forms": 0, "csv": 0, "companies": len(companies)})
        requested_org = (request.args.get("org") or "").strip()
        if requested_org and (not requested_org.isdigit() or int(requested_org) not in ids):
            abort(403)
        if requested_org:
            ids = [int(requested_org)]
        q = (request.args.get("q") or "").strip()[:120]
        kind = (request.args.get("kind") or "").strip()[:40]
        site = (request.args.get("site") or "").strip()[:250]
        allowed_kinds = {"csv", "users", "elementor_submissions"}
        if kind and kind not in allowed_kinds:
            abort(400)
        raw_page = (request.args.get("page") or "1")
        page = min(1000, max(1, int(raw_page))) if raw_page.isdigit() else 1
        stmt = select(Contact).outerjoin(Company, Contact.company_id == Company.id).where(
            Contact.organization_id.in_(ids))
        if q:
            pattern = "%" + q.replace("%", r"\%").replace("_", r"\_") + "%"
            stmt = stmt.where(or_(Contact.name.ilike(pattern, escape="\\"),
                                  Contact.email.ilike(pattern, escape="\\"),
                                  Contact.phone.ilike(pattern, escape="\\"),
                                  Company.name.ilike(pattern, escape="\\")))
        if kind or site:
            exists_origin = select(ContactOrigin.contact_id).where(
                ContactOrigin.organization_id.in_(ids))
            if kind:
                exists_origin = exists_origin.where(ContactOrigin.source_kind == kind)
            if site:
                exists_origin = exists_origin.where(ContactOrigin.source_site == site)
            stmt = stmt.where(Contact.id.in_(exists_origin))
        page_size = 50
        contacts = g.db.scalars(stmt.order_by(Contact.name, Contact.id)
                                 .limit(page_size + 1).offset((page - 1) * page_size)).all() if ids else []
        has_next = len(contacts) > page_size
        contacts = contacts[:page_size]
        total_contacts = g.db.scalar(select(func.count(Contact.id)).where(
            Contact.organization_id.in_(ids))) if ids else 0
        source_counts = dict(g.db.execute(
            select(ContactOrigin.source_kind, func.count(func.distinct(ContactOrigin.contact_id)))
            .where(ContactOrigin.organization_id.in_(ids))
            .group_by(ContactOrigin.source_kind)).all()) if ids else {}
        company_count = g.db.scalar(select(func.count(Company.id)).where(
            Company.organization_id.in_(ids))) if ids else 0
        crm_stats = {"total": total_contacts or 0, "users": source_counts.get("users", 0),
                     "forms": source_counts.get("elementor_submissions", 0),
                     "csv": source_counts.get("csv", 0),
                     "companies": company_count or 0}
        companies = g.db.scalars(select(Company).where(Company.organization_id.in_(ids))
            .order_by(Company.name).limit(250)).all() if ids else []
        sources = g.db.scalars(select(FreshCoreSource).where(
            FreshCoreSource.organization_id.in_(ids)).order_by(FreshCoreSource.site_url)).all() if ids else []
        visible_contact_ids = [c.id for c in contacts]
        origins = g.db.scalars(select(ContactOrigin).where(
            ContactOrigin.organization_id.in_(ids),
            ContactOrigin.contact_id.in_(visible_contact_ids)).order_by(
                ContactOrigin.source_site)).all() if visible_contact_ids else []
        sites = g.db.scalars(select(ContactOrigin.source_site).where(
            ContactOrigin.organization_id.in_(ids)).distinct()
            .order_by(ContactOrigin.source_site).limit(250)).all() if ids else []
        # One chip per source and type (a form may be submitted repeatedly).
        # Preserve all source IDs in ContactOrigin for audit; collapse only UI.
        by_contact = {}
        grouped_origins = {}
        for origin in origins:
            key = (origin.contact_id, origin.source_kind, origin.source_site)
            if key not in grouped_origins:
                grouped_origins[key] = {"source_kind": origin.source_kind,
                                        "source_site": origin.source_site, "count": 0}
                by_contact.setdefault(origin.contact_id, []).append(grouped_origins[key])
            grouped_origins[key]["count"] += 1
        admin_ids = set(g.db.scalars(select(Membership.organization_id).where(
            Membership.user_id == g.user.id,
            Membership.role.in_(("owner", "admin"))
        )).all())
        return render_hub("database", companies=companies, contacts=contacts,
                          eligible_orgs=orgs, crm_sources=sources,
                          crm_admin_org_ids=admin_ids, crm_contact_origins=by_contact,
                          crm_sites=sites, crm_query=q, crm_kind=kind, crm_site=site,
                          crm_selected_org=requested_org, crm_page=page,
                          crm_has_next=has_next, crm_stats=crm_stats,
                          crm_email_review_ids=crm_email_review_ids(contacts))

    @app.post("/database/sources")
    @login_required
    def crm_connect_source():
        if not crm_schema_ready():
            abort(409, description="Nejprve spusťte databázovou migraci upgrade-db.")
        org_id = positive_id("organization_id")
        if not org_id:
            abort(400)
        try:
            organization_access(g.db, g.user.id, org_id, admin=True)
        except Forbidden:
            abort(403)
        try:
            site = canonical_site(required("site_url", 250))
            credential = request.form.get("accounting_read_key", "").strip()
            if not 32 <= len(credential) <= 256:
                raise FreshCoreError("Zadejte účetní READ klíč Fresh Core.")
            source = g.db.scalar(select(FreshCoreSource).where(
                FreshCoreSource.organization_id == org_id, FreshCoreSource.site_url == site))
            cipher = encrypt_password(credential, app.config["MAIL_ENCRYPTION_KEY"])
            # Verify actual scoped access before saving or replacing the key.
            temporary = FreshCoreSource(organization_id=org_id, site_url=site, credential=cipher)
            fetch_page(temporary, app.config["MAIL_ENCRYPTION_KEY"], "users", limit=1)
            if source:
                source.credential = cipher
                source.last_error = ""
            else:
                source = temporary
                g.db.add(source)
            audit("crm.core.connect", site, org_id)
            g.db.commit()
            flash("Web byl připojen. Kontakty načtete tlačítkem Synchronizovat.", "success")
        except (FreshCoreError, MailError, ValueError) as ex:
            flash(str(ex), "error")
        return redirect(url_for("database_hub", org=org_id))

    @app.post("/database/sources/<int:source_id>/preview")
    @login_required
    def crm_preview_source(source_id):
        if not crm_schema_ready():
            abort(409, description="Nejprve spusťte databázovou migraci upgrade-db.")
        source = g.db.get(FreshCoreSource, source_id)
        if not source:
            abort(404)
        try:
            organization_access(g.db, g.user.id, source.organization_id, write=True)
        except Forbidden:
            abort(403)
        try:
            counters = {"new": 0, "existing": 0, "skipped": 0}
            preview_emails = set()
            for kind in ("users", "elementor_submissions"):
                result = fetch_page(source, app.config["MAIL_ENCRYPTION_KEY"], kind, limit=50)
                for row in result["items"]:
                    email = str(row.get("email") or "").strip().lower()
                    if row.get("skip") or not email:
                        counters["skipped"] += 1
                    elif email in preview_emails or g.db.scalar(select(Contact.id).where(
                            Contact.organization_id == source.organization_id,
                            func.lower(Contact.email) == email).limit(1)):
                        counters["existing"] += 1
                    else:
                        counters["new"] += 1
                    if email:
                        preview_emails.add(email)
            flash(f"Náhled prvních 50 z každého zdroje: {counters['new']} nových, "
                  f"{counters['existing']} známých/shodných, {counters['skipped']} bez kontaktu. "
                  "Žádná data nebyla zapsána.", "success")
        except FreshCoreError as ex:
            flash(str(ex), "error")
        return redirect(url_for("database_hub", org=source.organization_id))

    @app.post("/database/sources/<int:source_id>/sync")
    @login_required
    def crm_sync_source(source_id):
        if not crm_schema_ready():
            abort(409, description="Nejprve spusťte databázovou migraci upgrade-db.")
        source = g.db.get(FreshCoreSource, source_id)
        if not source:
            abort(404)
        try:
            organization_access(g.db, g.user.id, source.organization_id, write=True)
        except Forbidden:
            abort(403)
        try:
            totals, pending = synchronize_source(g.db, source, app.config["MAIL_ENCRYPTION_KEY"])
            audit("crm.core.sync", f"source={source.id};new={totals['created']};linked={totals['linked']}", source.organization_id)
            g.db.commit()
            message = (f"Synchronizace: {totals['created']} nových, {totals['linked']} propojených, "
                       f"{totals['skipped']} přeskočených.")
            if pending:
                message += " Další dávku načtete opětovným kliknutím."
            flash(message, "success")
        except FreshCoreError as ex:
            g.db.rollback()
            source = g.db.get(FreshCoreSource, source_id)
            source.last_error = str(ex)[:240]
            g.db.commit()
            flash(str(ex) + " Import této dávky nebyl uložen.", "error")
        return redirect(url_for("database_hub", org=source.organization_id))

    @app.post("/database/import")
    @login_required
    def import_contacts_csv():
        if not crm_schema_ready():
            abort(409, description="Nejprve spusťte databázovou migraci upgrade-db.")
        org_id = positive_id("organization_id")
        if not org_id:
            abort(400, description="Vyber firmu pro import")
        try:
            organization_access(g.db, g.user.id, org_id, write=True)
        except Forbidden:
            abort(403)
        uploaded = request.files.get("file")
        if not uploaded or not uploaded.filename.lower().endswith(".csv"):
            flash("Vyber soubor CSV.", "error")
            return redirect(url_for("database_hub"))
        try:
            entries, csv_report = analyze_contacts(uploaded.stream.read(MAX_CSV_BYTES + 1))
        except ImportErrorCSV as ex:
            flash(str(ex), "error")
            return redirect(url_for("database_hub"))
        csv_warning = ""
        if csv_report["invalid_email_rows"]:
            rows = ", ".join(str(n) for n in csv_report["problem_rows"])
            csv_warning = (
                f" {csv_report['invalid_email_rows']} řádků s neplatnou adresou "
                f"(např. {rows}); {csv_report['needs_review']} kontaktů má "
                "e-mail uložený jen k pozdějšímu ověření, ne k odesílání."
            )
        if csv_report["skipped_rows"]:
            csv_warning += f" {csv_report['skipped_rows']} záznamů bez kontaktních údajů vynecháno."
        contact_entries = [row for row in entries if row.get("entity_type") != "company"]
        company_entries = [row for row in entries if row.get("entity_type") == "company"]
        emails = {row["email"].lower() for row in contact_entries if row["email"]}
        existing_contacts = g.db.scalars(select(Contact).where(
            Contact.organization_id == org_id, func.lower(Contact.email).in_(emails)
        ).order_by(Contact.id)).all() if emails else []
        # The oldest canonical contact wins when legacy records share an email.
        existing_by_email = {c.email.lower(): c for c in reversed(existing_contacts)}
        seen = set(existing_by_email)
        source_label = field("source_name", 170) or uploaded.filename[:170]
        duplicates = sum(1 for item in contact_entries if item["email"] and item["email"] in seen)
        company_names = {row["company_name"].casefold() for row in entries if row["company_name"]}
        existing_companies = g.db.scalars(select(Company).where(
            Company.organization_id == org_id)).all() if company_names else []
        mapped = {company.name.casefold(): company for company in existing_companies
                  if company.name.casefold() in company_names}
        matched_companies = sum(1 for row in company_entries
                                if row["company_name"].casefold() in mapped)
        if field("mode", 16) == "preview":
            flash(
                f"Kontrola CSV: {csv_report['read_rows']} datových řádků, "
                f"{len(contact_entries)} osobních kontaktů a "
                f"{len(company_entries)} firem bez kontaktní osoby; "
                f"{duplicates} shodných e-mailů, "
                f"{matched_companies} již známých firem."
                + csv_warning + " Nic nebylo zapsáno. Import potvrď dalším nahráním souboru.",
                "success")
            return redirect(url_for("database_hub"))
        if field("mode", 16) != "import":
            abort(400, description="Neplatný režim importu")
        if company_entries and not inspect(g.db.get_bind()).has_table("company_origins"):
            flash("Před importem firem spusťte jednou bezpečnou migraci: flask upgrade-db.", "error")
            return redirect(url_for("database_hub"))
        added = 0
        skipped = 0
        pending = []
        no_email_imported = set()

        def flush_new_contacts():
            # Avoid one SQL INSERT round-trip per new person; retain a single
            # request transaction so a failed import does not become half-saved.
            if not pending:
                return
            g.db.flush()
            for contact, label, identity in pending:
                g.db.add(ContactOrigin(
                    organization_id=org_id, contact_id=contact.id,
                    source_site="CSV: " + label, source_kind="csv",
                    external_id=identity,
                ))
                if contact.email:
                    existing_by_email[contact.email.lower()] = contact
            pending.clear()

        for item in contact_entries:
            email = item["email"].lower()
            label = (str(item["attributes"].get("zdroj") or "").strip()[:170] or source_label)
            noemail_key = hashlib.sha256(json.dumps({
                "name": item["name"].strip().casefold(),
                "phone": item["phone"].strip(),
                "company": item["company_name"].strip().casefold(),
            }, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            identity = email or ("noemail:" + noemail_key)
            if not email:
                if (label, identity) in no_email_imported:
                    skipped += 1
                    continue
                old_origin = g.db.scalar(select(ContactOrigin).where(
                    ContactOrigin.organization_id == org_id,
                    ContactOrigin.source_site == "CSV: " + label,
                    ContactOrigin.source_kind == "csv",
                    ContactOrigin.external_id == identity,
                ))
                if old_origin:
                    old_origin.last_seen_at = now()
                    skipped += 1
                    continue
            if email and email in seen:
                if email not in existing_by_email:
                    flush_new_contacts()
                existing = existing_by_email.get(email)
                if existing:
                    update_csv_origin(g.db, existing, label)
                skipped += 1
                continue
            metadata = {
                "import_source": "csv", "imported_at": now().isoformat(),
                "fields": item["attributes"],
            }
            if item["company_name"] and item["company_name"].casefold() not in mapped:
                metadata["company_name_from_csv"] = item["company_name"]
            contact = Contact(organization_id=org_id,
                              company_id=(mapped[item["company_name"].casefold()].id
                                          if item["company_name"].casefold() in mapped else None),
                              name=item["name"], email=email, phone=item["phone"],
                              metadata_json=json.dumps(metadata, ensure_ascii=False))
            g.db.add(contact)
            pending.append((contact, label, identity))
            if email:
                seen.add(email)
            else:
                no_email_imported.add((label, identity))
            if len(pending) >= 200:
                flush_new_contacts()
            added += 1
        flush_new_contacts()
        company_added = company_linked = company_repeated = 0
        for item in company_entries:
            company_name = item["company_name"].strip()
            if not company_name:
                continue
            normalized = company_name.casefold()
            external_id = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            source_site = "CSV: " + source_label
            # A source link is stronger than the editable display name.
            # Check it FIRST so a user's corrected company name does not
            # create a duplicate on the next import of the same CSV.
            origin = g.db.scalar(select(CompanyOrigin).where(
                CompanyOrigin.organization_id == org_id,
                CompanyOrigin.source_site == source_site,
                CompanyOrigin.source_kind == "csv",
                CompanyOrigin.external_id == external_id,
            ))
            if origin:
                linked_company = g.db.get(Company, origin.company_id)
                if linked_company and linked_company.organization_id == org_id:
                    origin.last_seen_at = now()
                    company_repeated += 1
                    continue
                g.db.rollback()
                flash("Zdroj firmy odkazuje na neexistující záznam. Import nebyl uložen; zkontrolujte CRM.", "error")
                return redirect(url_for("database_hub"))
            company = mapped.get(normalized)
            if not company:
                company = Company(organization_id=org_id, name=company_name[:190])
                g.db.add(company)
                g.db.flush()
                mapped[normalized] = company
                company_added += 1
            g.db.add(CompanyOrigin(
                organization_id=org_id, company_id=company.id,
                source_site=source_site, source_kind="csv",
                external_id=external_id,
                metadata_json=json.dumps({
                    "fields": item["attributes"],
                    "review_status": "unverified",
                }, ensure_ascii=False),
            ))
            company_linked += 1
        audit("contacts.csv_import",
              f"contacts_added={added}, contacts_matched={skipped}, "
              f"companies_added={company_added}, company_sources={company_linked}",
              org_id)
        g.db.commit()
        flash(
            f"Import dokončen: {added} nových kontaktů, {skipped} shodných; "
            f"{company_added} nových firem a {company_linked} firemních zdrojů "
            f"({company_repeated} opakovaných)."
            + csv_warning
            + " Neplatné e-maily nejsou použitelné pro rozesílání. "
              "Marketingové souhlasy se automaticky nepřidělují.",
            "success")
        return redirect(url_for("database_hub"))

    def task_due_from_form():
        raw_due = field("due", 10)
        try:
            return datetime.strptime(raw_due, "%Y-%m-%d") if raw_due else None
        except ValueError:
            abort(400, description="Neplatný termín úkolu")

    def task_write_access(task):
        """Project editor may update only their project, not the whole company."""
        if task.project_id:
            project_or_403(task.project_id, write=True)
        else:
            try:
                organization_access(g.db, g.user.id, task.organization_id, write=True)
            except Forbidden:
                abort(403)

    def task_redirect(task):
        if field("return_dashboard", 5) == "1":
            return redirect(url_for("home"))
        requested = positive_id("return_project")
        if requested and task.project_id == requested:
            return redirect(url_for("project_detail", project_id=requested))
        return redirect(url_for("task_hub", task=task.id))

    @app.get("/tasks")
    @login_required
    def task_hub():
        ctx, orgs, projects = current_scope()
        tasks = visible_tasks(g.db, orgs, projects)
        editable = set()
        writable_orgs = []
        for org in ctx["orgs"]:
            try:
                organization_access(g.db, g.user.id, org.id, write=True)
                writable_orgs.append(org)
            except Forbidden:
                continue
        writable_projects = set()
        for project in ctx["accessible_projects"]:
            try:
                project_access(g.db, g.user.id, project.id, write=True)
                writable_projects.add(project.id)
            except Forbidden:
                continue
        for task in tasks:
            try:
                if task.project_id:
                    project_access(g.db, g.user.id, task.project_id, write=True)
                else:
                    organization_access(g.db, g.user.id, task.organization_id, write=True)
                editable.add(task.id)
            except Forbidden:
                continue
        today = prague_today()
        return render_hub("tasks", tasks=tasks, eligible_orgs=orgs, projects=projects,
                          editable_task_ids=editable, writable_project_ids=writable_projects,
                          writable_org_ids={o.id for o in writable_orgs},
                          writable_orgs=writable_orgs, all_editable_projects=ctx["accessible_projects"],
                          project_lookup={p.id:p for p in ctx["accessible_projects"]},
                          today=today,
                          due_today_count=sum(not t.done and t.due_at is not None
                                              and t.due_at.date() == today for t in tasks),
                          overdue_count=sum(not t.done and t.due_at is not None
                                            and t.due_at.date() < today for t in tasks))

    @app.post("/tasks")
    @login_required
    def create_task_hub():
        org_id = positive_id("organization_id")
        project_id = positive_id("project_id")
        if not org_id:
            abort(400, description="Vyberte firmu")
        if field("project_id", 20) and not project_id:
            abort(400, description="Neplatný projekt")
        if project_id:
            project = project_or_403(project_id, write=True)
            if project.organization_id != org_id:
                abort(400, description="Projekt nepatří vybrané firmě")
        else:
            try:
                organization_access(g.db, g.user.id, org_id, write=True)
            except Forbidden:
                abort(403)
        task = Task(organization_id=org_id, project_id=project_id,
                    title=required("title", 240),
                    description=field("description", 5000),
                    due_at=task_due_from_form())
        g.db.add(task)
        g.db.flush()
        audit("task.create", task.id, org_id)
        g.db.commit()
        flash("Úkol uložen", "success")
        return task_redirect(task)

    @app.post("/tasks/<int:task_id>/edit")
    @login_required
    def edit_task_hub(task_id):
        task = g.db.get(Task, task_id)
        if task is None:
            abort(404)
        task_write_access(task)
        requested = field("project_id", 20)
        target_id = positive_id("project_id")
        if requested and not target_id:
            abort(400, description="Neplatný projekt")
        if target_id:
            target = project_or_403(target_id, write=True)
            if target.organization_id != task.organization_id:
                abort(400, description="Projekt nepatří firmě úkolu")
        else:
            # Project-only editors may not expose a task as company-wide.
            try:
                organization_access(g.db, g.user.id, task.organization_id, write=True)
            except Forbidden:
                abort(403)
        task.title = required("title", 240)
        task.description = field("description", 5000)
        task.due_at = task_due_from_form()
        task.project_id = target_id
        audit("task.edit", task.id, task.organization_id)
        g.db.commit()
        flash("Úkol upraven", "success")
        return task_redirect(task)

    @app.post("/tasks/<int:task_id>/field")
    @login_required
    def update_task_field_hub(task_id):
        """One field at a time: no silent overwrite of the remaining task."""
        task = g.db.get(Task, task_id)
        if task is None:
            abort(404)
        task_write_access(task)
        name = required("field", 30)
        value = field("value", 5000)
        if name == "title":
            if not value or len(value) > 240:
                abort(400, description="Název úkolu musí mít 1 až 240 znaků")
            task.title = value
        elif name == "description":
            task.description = value
        elif name == "due":
            try:
                task.due_at = datetime.strptime(value, "%Y-%m-%d") if value else None
            except ValueError:
                abort(400, description="Neplatný termín úkolu")
        elif name == "organization_id":
            if not value.isdigit() or int(value) < 1:
                abort(400, description="Vyberte firmu")
            destination_id = int(value)
            # Even project-only editors must not move tasks to the company
            # space. Require write access to BOTH origin and destination.
            try:
                organization_access(g.db, g.user.id, task.organization_id, write=True)
                organization_access(g.db, g.user.id, destination_id, write=True)
            except Forbidden:
                abort(403)
            if task.organization_id != destination_id:
                previous_org = task.organization_id
                task.organization_id = destination_id
                task.project_id = None  # Projects never cross organization ownership.
                audit("task.organization.change.out", task.id, previous_org)
                audit("task.organization.change.in", task.id, destination_id)
                flash("Firma změněna. Původní projekt byl odpojen; případně vyber nový.", "success")
        elif name == "project_id":
            if value and (not value.isdigit() or int(value) < 1):
                abort(400, description="Neplatný projekt")
            new_project_id = int(value) if value else None
            if new_project_id:
                project = project_or_403(new_project_id, write=True)
                if project.organization_id != task.organization_id:
                    abort(400, description="Projekt patří jiné firmě. Nejdřív změň firmu úkolu.")
            else:
                try:
                    organization_access(g.db, g.user.id, task.organization_id, write=True)
                except Forbidden:
                    abort(403)
            task.project_id = new_project_id
        else:
            abort(400, description="Tuto položku úkolu nelze upravovat")
        audit("task.field.edit", f"{task.id}:{name}", task.organization_id)
        g.db.commit()
        return task_redirect(task)

    @app.post("/tasks/<int:task_id>/toggle")
    @login_required
    def toggle_task_hub(task_id):
        task = g.db.get(Task, task_id)
        if not task:
            abort(404)
        task_write_access(task)
        task.done = not task.done
        audit("task.toggle", task_id, task.organization_id)
        g.db.commit()
        return task_redirect(task)

    def mailbox_credential_ok(box):
        try:
            return bool(decrypt_mailbox_credential(box, app.config["MAIL_ENCRYPTION_KEY"]))
        except Exception:
            return False

    def mail_account_context():
        ctx = base_context()
        boxes = visible_mailboxes(g.db, g.user.id, ctx["orgs"])
        admin_ids = set(g.db.scalars(select(Membership.organization_id).where(
            Membership.user_id == g.user.id, Membership.role.in_(("owner", "admin"))
        )).all())
        admin_orgs = [o for o in ctx["orgs"] if o.id in admin_ids]
        checks = {}
        if boxes and connection_check_schema_ready():
            checks = {c.mailbox_id: c for c in g.db.scalars(
                select(MailboxConnectionCheck).where(
                    MailboxConnectionCheck.mailbox_id.in_([b.id for b in boxes])))}
        # Only administrators of the owning firm see technical credential status.
        credential_ok = {b.id: mailbox_credential_ok(b) for b in boxes if b.organization_id in admin_ids}
        return dict(account_mailboxes=sorted(boxes, key=lambda b: b.label.casefold()),
                    admin_orgs=admin_orgs, admin_ids=admin_ids, checks=checks,
                    credential_ok=credential_ok, org_names={o.id:o.name for o in ctx["orgs"]})

    @app.route("/mail/accounts", methods=["GET", "POST"])
    @login_required
    def mail_accounts():
        if request.method == "GET":
            return redirect(url_for("account_hub", _anchor="mail-accounts"), code=303)
        ctx = mail_account_context()
        oid = positive_id("organization_id")
        if oid not in {o.id for o in ctx["admin_orgs"]}:
            abort(403)
        return add_mailbox(oid)

    @app.get("/account")
    @login_required
    def account_hub():
        ctx = base_context()
        return render_hub("account", eligible_orgs=ctx["orgs"],
                          all_projects=ctx["accessible_projects"], **mail_account_context())

    @app.get("/account/fresh-key/central")
    def fresh_key_central():
        # Initiated by the central Fresh Key account. No separate consent form.
        code=request.args.get("code","")
        if code:
            if not re.fullmatch(r"[A-Za-z0-9_-]{56}",code):abort(400)
            session["ema_central_link"]={"code":code,"expires":int(time())+300}
            response=redirect(url_for("fresh_key_central"),code=303)
            response.headers["Referrer-Policy"]="no-referrer"
            response.headers["Cache-Control"]="no-store"
            return response
        pending=session.get("ema_central_link")
        if not isinstance(pending,dict) or pending.get("expires",0)<time():abort(400)
        if not g.user:return redirect(url_for("login"),code=303)
        session.pop("ema_central_link",None)
        target="https://aiengine.freshcrackers.cz/account/fresh-key"
        try:
            key=active_engine_key()
            fresh_integration.central_link(app.config["EMA_AI_ENGINE_BASE_URL"],key,
                {"code":pending["code"],"external_user_id":str(g.user.id),"email":g.user.email})
        except fresh_integration.FreshKeyLinkError as exc:
            record_mail_incident("fk_"+exc.code)
            return redirect(target+"?ema_error="+exc.code,code=303)
        except AssistantError:
            record_mail_incident("fk_engine_key_missing")
            return redirect(target+"?ema_error=engine_key_missing",code=303)
        except Exception:
            record_mail_incident("fk_engine_unavailable")
            return redirect(target+"?ema_error=engine_unavailable",code=303)
        audit("fresh_key.central_link",str(g.user.id))
        g.db.commit()
        return redirect(target+"?notice=worker_connected",code=303)

    @app.post("/account/fresh-key/link")
    @login_required
    def fresh_key_link():
        from urllib.parse import urlencode, urlsplit
        origin=app.config["EMA_FRESH_CHAT_HOST_ORIGIN"]
        parsed=urlsplit(origin)
        base=app.config["EMA_AI_ENGINE_BASE_URL"].rstrip("/")
        if (base!="https://aiengine.freshcrackers.cz" or parsed.scheme!="https" or not parsed.hostname
            or not parsed.hostname.endswith(".freshcrackers.cz") or origin!="https://"+parsed.netloc
            or parsed.username or parsed.password):
            flash("Fresh Key: nejprve nastav správnou adresu Emy a Engine.", "error")
            return redirect(url_for("account_hub"))
        try:
            active_engine_key()
        except AssistantError as exc:
            flash(str(exc), "error")
            return redirect(url_for("account_hub"))
        state=secrets.token_urlsafe(32)
        session["ema_fresh_key_link"]={"state":state,"uid":g.user.id,"expires":int(__import__("time").time())+600}
        return redirect(base+"/fresh-key/sso/authorize?"+urlencode({"app_code":"ema","state":state,"return_url":origin+"/account/fresh-key/callback"}),code=303)

    @app.get("/account/fresh-key/callback")
    @login_required
    def fresh_key_callback():
        pending=session.pop("ema_fresh_key_link",None)
        state=request.args.get("state","")
        code=request.args.get("fresh_key_code","")
        if (not isinstance(pending,dict) or pending.get("uid")!=g.user.id or
            pending.get("expires",0)<int(__import__("time").time()) or not secrets.compare_digest(state,pending.get("state",""))
            or not re.fullmatch(r"[A-Za-z0-9_-]{40,128}",code)):
            abort(403)
        try:
            key=active_engine_key()
            base=app.config["EMA_AI_ENGINE_BASE_URL"]
            data=fresh_integration.engine_sso(base,key,"exchange",{"app_code":"ema","code":code})
            external=data.get("external_user_id")
            if external is not None and str(external)!=str(g.user.id):
                raise ValueError("Tento Fresh Key účet je již propojen s jiným účtem Emy.")
            if external is None:
                binding=data.get("binding_token")
                if not isinstance(binding,str) or not binding:raise ValueError("Fresh Key neposkytl vazbu.")
                fresh_integration.engine_sso(base,key,"bind",{"app_code":"ema","binding_token":binding,"external_user_id":str(g.user.id)})
            audit("fresh_key.link",str(g.user.id))
            g.db.commit()
            flash("Účet Emy je propojen s Fresh Key.", "success")
        except (ValueError,AssistantError) as exc:
            flash(str(exc),"error")
        except Exception:
            flash("Fresh Key nyní není dostupný.","error")
        return redirect(url_for("account_hub"),code=303)

    @app.post("/account/profile")
    @login_required
    def update_my_profile():
        """Edit the signed-in user's display name, not company/mail identities."""
        name = required("name", 120)
        if len(name) < 2 or any(ord(char) < 32 for char in name):
            abort(400, description="Zobrazované jméno musí obsahovat 2–120 znaků")
        g.user.name = name
        audit("account.profile.change", str(g.user.id))
        g.db.commit()
        flash("Zobrazované jméno bylo změněno.", "success")
        return redirect(url_for("account_hub"))

    @app.post("/account/password")
    @login_required
    def change_my_password():
        """Current password required; do not log, return, or email credentials."""
        old = request.form.get("current_password") or ""
        new = request.form.get("new_password") or ""
        confirmation = request.form.get("confirm_password") or ""
        if not check_password_hash(g.user.password_hash, old):
            flash("Současné heslo není správné.", "error")
            return redirect(url_for("account_hub"))
        if not MIN_LOGIN_PASSWORD_LENGTH <= len(new) <= 128 or new != confirmation or new == old:
            flash("Nové heslo musí mít 11–128 znaků, být odlišné a obě zadání se musí shodovat.", "error")
            return redirect(url_for("account_hub"))
        g.user.password_hash = generate_password_hash(new)
        audit("account.password.change", str(g.user.id))
        fresh_integration.revoke(g.db, g.user.id, all_sessions=True)
        g.db.commit()
        session.clear()
        flash("Heslo bylo změněno. Přihlas se novým heslem.", "success")
        return redirect(url_for("login"))

    @app.post("/projects")
    @login_required
    def create_project():
        # The project belongs to one company for storage, accounting and access controls.
        org_id = positive_id("organization_id")
        if not org_id:
            abort(400, description="Nejdříve vyberte firmu")
        try:
            organization_access(g.db, g.user.id, org_id, write=True)
        except Forbidden:
            abort(403)
        kind = field("kind", 20) or "other"
        if kind not in PROJECT_KINDS:
            abort(400, description="Neplatný typ projektu")
        item = Project(organization_id=org_id, name=required("name"),
                       kind=kind, description=field("description", 1500))
        g.db.add(item)
        audit("project.create", item.name, org_id)
        g.db.commit()
        return redirect(url_for("project_detail", project_id=item.id))

    @app.post("/organizations")
    @login_required
    def create_organization():
        name = required("name", 160)
        org = Organization(name=name)
        g.db.add(org)
        g.db.flush()
        g.db.add(Membership(organization_id=org.id, user_id=g.user.id, role="owner"))
        audit("org.create", org.id, org.id)
        g.db.commit()
        flash("Firma byla založena. Nyní jí můžeš přiřadit první projekt.", "success")
        return redirect(url_for("account_hub"))

    @app.route("/org/<int:org_id>")
    @org_required
    def organization_home(org_id):
        counts = {"companies": g.db.scalar(select(func.count(Company.id)).where(Company.organization_id == org_id)),
                  "projects": g.db.scalar(select(func.count(Project.id)).where(Project.organization_id == org_id)),
                  "mailboxes": g.db.scalar(select(func.count(Mailbox.id)).where(Mailbox.organization_id == org_id)),
                  "tasks": g.db.scalar(select(func.count(Task.id)).where(Task.organization_id == org_id, Task.done.is_(False)))}
        return render("org-home", counts=counts)

    @app.route("/org/<int:org_id>/clients")
    @org_required
    def clients(org_id):
        search = (request.args.get("q") or "").strip()[:100]
        query = select(Company).where(Company.organization_id == org_id)
        if search:
            query = query.where(Company.name.ilike(
                "%" + search.replace("%", r"\%").replace("_", r"\_") + "%", escape="\\"))
        companies = g.db.scalars(query.order_by(Company.name).limit(150)).all()
        contacts = g.db.scalars(select(Contact).where(
            Contact.organization_id == org_id).order_by(Contact.id.desc()).limit(100)).all()
        company_details = {}
        if inspect(g.db.get_bind()).has_table("company_origins") and companies:
            origins = g.db.scalars(select(CompanyOrigin).where(
                CompanyOrigin.organization_id == org_id,
                CompanyOrigin.company_id.in_([c.id for c in companies])).order_by(
                CompanyOrigin.id.desc())).all()
            for origin in origins:
                try:
                    payload = json.loads(origin.metadata_json or "{}")
                except (ValueError, TypeError):
                    payload = {}
                fields = payload.get("fields", {}) if isinstance(payload, dict) else {}
                if not isinstance(fields, dict):
                    fields = {}
                company_details.setdefault(origin.company_id, []).append({
                    "source": origin.source_site,
                    "fields": fields,
                    "review": payload.get("review_status", "unverified"),
                })
        return render("clients", companies=companies, contacts=contacts,
                      company_details=company_details, clients_query=search)

    @app.post("/org/<int:org_id>/clients")
    @org_required
    def add_company(org_id):
        obj = Company(organization_id=org_id, name=required("name"), ico=field("ico", 32), email=field("email"), phone=field("phone", 60))
        g.db.add(obj)
        audit("client.create", obj.name, org_id)
        g.db.commit()
        flash("Klient uložen", "success")
        return redirect(url_for("clients", org_id=org_id))

    def crm_form_result(org_id, message, *, field_name=None, status=200):
        # Only opted-in editors receive structured feedback. Existing HTML
        # form POSTs and their authorization/CSRF checks remain unchanged.
        if request.headers.get("X-Fresh-Form") == "1":
            if status == 200:
                flash(message, "success")
            return {"ok": status == 200, "message": message, "field": field_name}, status
        flash(message, "success" if status == 200 else "error")
        return redirect(url_for("clients", org_id=org_id))

    @app.post("/org/<int:org_id>/clients/<int:company_id>/edit")
    @org_required
    def edit_company(org_id, company_id):
        try:
            organization_access(g.db, g.user.id, org_id, write=True)
        except Forbidden:
            abort(403)
        company = g.db.get(Company, company_id)
        if not company or company.organization_id != org_id:
            abort(404)
        name = field("name", 190).strip()
        if not name:
            return crm_form_result(org_id, "Název firmy je nutné zachovat.", field_name="name", status=422)
        company.name = name
        company.ico = field("ico", 32)
        company.email = field("email", 190)
        company.phone = field("phone", 60)
        company.notes = field("notes", 5000)
        audit("crm.company.edit", company.id, org_id)
        g.db.commit()
        return crm_form_result(org_id, "Firma upravena, původní zdroje zůstaly zachované.")

    @app.post("/org/<int:org_id>/contacts/<int:contact_id>/edit")
    @org_required
    def edit_contact(org_id, contact_id):
        try:
            organization_access(g.db, g.user.id, org_id, write=True)
        except Forbidden:
            abort(403)
        contact = g.db.get(Contact, contact_id)
        if not contact or contact.organization_id != org_id:
            abort(404)
        email = field("email", 190).strip().lower()
        if email and not re.fullmatch(r"[^\s@,;:<>()\[\]]+@[^\s@,;:<>()\[\]]+\.[^\s@,;:<>()\[\]]+", email):
            return crm_form_result(org_id, "Neplatný e-mail. Oprav ho nebo ponech prázdný.", field_name="email", status=422)
        if email:
            duplicate = g.db.scalar(select(Contact.id).where(
                Contact.organization_id == org_id,
                func.lower(Contact.email) == email,
                Contact.id != contact_id).limit(1))
            if duplicate:
                return crm_form_result(org_id, "E-mail již patří jinému kontaktu; nevytvářím duplicitu.", field_name="email", status=409)
        new_company_id = positive_id("company_id")
        if field("company_id", 20) and not new_company_id:
            return crm_form_result(org_id, "Neplatná klientská firma.", field_name="company_id", status=422)
        if new_company_id:
            dest = g.db.get(Company, new_company_id)
            if not dest or dest.organization_id != org_id:
                abort(400, description="Firma kontaktu nepatří do tohoto pracovního prostoru.")
        name = field("name", 190).strip()
        contact.name = name or email or field("phone", 60) or contact.name
        contact.email = email
        contact.phone = field("phone", 60)
        contact.company_id = new_company_id
        if email:
            try:
                metadata = json.loads(contact.metadata_json or "{}")
                if isinstance(metadata, dict):
                    fields = metadata.get("fields")
                    if isinstance(fields, dict) and fields.get("email_stav") == "neovereny":
                        fields["email_stav"] = "opraveno_rucne"
                        contact.metadata_json = json.dumps(metadata, ensure_ascii=False)
            except (TypeError, ValueError):
                pass
        audit("crm.contact.edit", contact.id, org_id)
        g.db.commit()
        return crm_form_result(org_id, "Kontakt upraven, zdrojové vazby zachovány.")

    @app.post("/org/<int:org_id>/contacts")
    @org_required
    def add_contact(org_id):
        company_id = positive_id("company_id")
        if company_id:
            obj = g.db.get(Company, company_id)
            if not obj or obj.organization_id != org_id:
                abort(400, description="Firma kontaktu není ve vašem účtu")
        g.db.add(Contact(organization_id=org_id, company_id=company_id, name=required("name"), email=field("email"), phone=field("phone", 60)))
        audit("contact.create", "", org_id)
        g.db.commit()
        return redirect(url_for("clients", org_id=org_id))

    @app.route("/org/<int:org_id>/pipeline")
    @org_required
    def pipeline(org_id):
        projects_in_org = g.db.scalars(select(Project).where(Project.organization_id == org_id)
            .order_by(Project.name)).all()
        selected_id = request.args.get("project", type=int)
        if selected_id and selected_id not in {p.id for p in projects_in_org}:
            abort(403)
        conditions = [Opportunity.organization_id == org_id]
        if selected_id:
            conditions.append(Opportunity.project_id == selected_id)
        opps = g.db.scalars(select(Opportunity).where(*conditions)
            .order_by(Opportunity.id.desc()).limit(150)).all()
        companies = g.db.scalars(select(Company).where(Company.organization_id == org_id)
            .order_by(Company.name)).all()
        return render("pipeline", opportunities=opps, companies=companies,
                      pipeline_projects=projects_in_org, pipeline_project_id=selected_id)

    @app.post("/org/<int:org_id>/pipeline")
    @org_required
    def add_opportunity(org_id):
        company_id = positive_id("company_id")
        if company_id and (not (c := g.db.get(Company, company_id)) or c.organization_id != org_id):
            abort(400)
        pid = positive_id("project_id")
        if pid and (not (project := g.db.get(Project, pid)) or project.organization_id != org_id):
            abort(400, description="Projekt nepatří této firmě")
        opp = Opportunity(organization_id=org_id, company_id=company_id, project_id=pid,
                          title=required("title"))
        g.db.add(opp)
        audit("opportunity.create", opp.title, org_id)
        g.db.commit()
        return redirect(url_for("pipeline", org_id=org_id, project=pid) if pid
                        else url_for("pipeline", org_id=org_id))

    @app.post("/org/<int:org_id>/pipeline/<int:opportunity_id>/stage")
    @org_required
    def change_stage(org_id, opportunity_id):
        opp = g.db.get(Opportunity, opportunity_id)
        if not opp or opp.organization_id != org_id:
            abort(404)
        stage = field("stage", 24)
        if stage not in STAGES:
            abort(400)
        opp.stage = stage
        audit("opportunity.stage", f"{opp.id}:{stage}", org_id)
        g.db.commit()
        return redirect(url_for("pipeline", org_id=org_id))

    @app.route("/org/<int:org_id>/projects")
    @org_required
    def projects(org_id):
        rows = g.db.scalars(select(Project).where(Project.organization_id == org_id).order_by(Project.id.desc()).limit(120)).all()
        return render("projects", projects=rows)

    @app.post("/org/<int:org_id>/projects")
    @org_required
    def add_project(org_id):
        kind = field("kind", 20) or "other"
        if kind not in PROJECT_KINDS:
            abort(400)
        item = Project(organization_id=org_id, name=required("name"),
                       kind=kind, description=field("description", 1500))
        g.db.add(item)
        audit("project.create", item.name, org_id)
        g.db.commit()
        return redirect(url_for("project_detail", project_id=item.id))

    @app.route("/project/<int:project_id>")
    @login_required
    def project_detail(project_id):
        project = project_or_403(project_id)
        g.project = project
        # Project-only guests do not gain company-wide navigation or access.
        if g.db.scalar(select(Membership.id).where(
            Membership.organization_id == project.organization_id,
            Membership.user_id == g.user.id)):
            g.org = g.db.get(Organization, project.organization_id)
        rows = g.db.scalars(select(Task).where(
            Task.project_id == project_id, Task.organization_id == project.organization_id
        ).order_by(Task.done, Task.due_at.is_(None), Task.due_at.asc(), Task.id.desc()).limit(200)).all()
        role = g.db.scalar(select(Membership.role).where(
            Membership.organization_id == project.organization_id,
            Membership.user_id == g.user.id))
        opps = g.db.scalars(select(Opportunity).where(
            Opportunity.organization_id == project.organization_id,
            Opportunity.project_id == project.id
        ).order_by(Opportunity.id.desc()).limit(30)).all()
        try:
            project_or_403(project_id, write=True)
            can_edit = True
        except Exception as ex:
            if getattr(ex, "code", None) != 403:
                raise
            can_edit = False
        ctx = base_context()
        writable_orgs = []
        for org in ctx["orgs"]:
            try:
                organization_access(g.db, g.user.id, org.id, write=True)
                writable_orgs.append(org)
            except Forbidden:
                continue
        writable_project_ids = set()
        for candidate in ctx["accessible_projects"]:
            try:
                project_access(g.db, g.user.id, candidate.id, write=True)
                writable_project_ids.add(candidate.id)
            except Forbidden:
                continue
        mailboxes = visible_mailboxes(g.db, g.user.id, ctx["orgs"])
        mail_lookup = {b.id: b for b in mailboxes}
        linked_mail = g.db.scalars(select(MailMessage).join(MailFolder, MailMessage.folder_id == MailFolder.id).where(
            MailMessage.project_id == project.id, MailMessage.mailbox_id.in_(mail_lookup),
            MailMessage.mailbox_id == MailFolder.mailbox_id, MailMessage.uidvalidity == MailFolder.uidvalidity,
            MailMessage.moved.is_(False)
        ).order_by(MailMessage.sent_at.desc(), MailMessage.id.desc()).limit(100)).all()
        project_members = g.db.execute(select(ProjectGrant, User).join(User, ProjectGrant.user_id == User.id)
            .where(ProjectGrant.project_id == project.id).order_by(User.name)).all() if role in ("owner","admin") else []
        return render_hub("project", project=project, tasks=rows,
                          linked_mail=linked_mail, mail_lookup=mail_lookup, project_members=project_members,
                          project_opportunities=opps, can_edit_project=can_edit,
                          can_manage=role in ("owner", "admin"),
                          writable_orgs=writable_orgs,
                          writable_org_ids={o.id for o in writable_orgs},
                          all_editable_projects=ctx["accessible_projects"],
                          writable_project_ids=writable_project_ids,
                          project_open_tasks=sum(not t.done for t in rows),
                          today=prague_today())

    @app.post("/project/<int:project_id>/edit")
    @login_required
    def edit_project_details(project_id):
        project = project_or_403(project_id, write=True)
        kind = field("kind", 20) or "other"
        if kind not in PROJECT_KINDS:
            abort(400, description="Neplatný typ projektu")
        project.name = required("name", 190)
        project.description = field("description", 5000)
        project.kind = kind
        audit("project.edit", project.id, project.organization_id)
        g.db.commit()
        flash("Projekt upraven", "success")
        return redirect(url_for("project_detail", project_id=project_id))

    @app.post("/project/<int:project_id>/status")
    @login_required
    def change_project_status(project_id):
        project = project_or_403(project_id, admin=True)
        status = field("status", 30)
        if status not in PROJ_STATES:
            abort(400)
        project.status = status
        audit("project.status", f"{project.id}:{status}", project.organization_id)
        g.db.commit()
        return redirect(url_for("project_detail", project_id=project_id))

    @app.post("/project/<int:project_id>/invite")
    @login_required
    def invite_to_project(project_id):
        project = project_or_403(project_id, admin=True)
        email = required("email").lower()
        role = field("role", 20)
        if role not in PROJECT_ROLES:
            abort(400)
        person = g.db.scalar(select(User).where(User.email == email, User.active.is_(True)))
        if not person:
            flash("Uživatel musí mít nejdříve vytvořený účet", "error")
            return redirect(url_for("project_detail", project_id=project_id))
        grant = g.db.scalar(select(ProjectGrant).where(ProjectGrant.project_id == project_id, ProjectGrant.user_id == person.id))
        if grant:
            grant.role = role
        else:
            g.db.add(ProjectGrant(project_id=project_id, user_id=person.id, role=role))
        audit("project.grant", f"project={project_id}, user={person.id}", project.organization_id)
        g.db.commit()
        flash("Přístup k projektu uložen", "success")
        return redirect(url_for("project_detail", project_id=project_id))

    @app.post("/project/<int:project_id>/members/<int:user_id>/remove")
    @login_required
    def revoke_project_member(project_id, user_id):
        project = project_or_403(project_id, admin=True)
        grant = g.db.scalar(select(ProjectGrant).where(
            ProjectGrant.project_id == project.id, ProjectGrant.user_id == user_id))
        if grant:
            g.db.delete(grant)
            audit("project.revoke", f"project={project.id}, user={user_id}", project.organization_id)
            g.db.commit()
        flash("Samostatný přístup k projektu odebrán.", "success")
        return redirect(url_for("project_detail", project_id=project_id))

    @app.route("/org/<int:org_id>/tasks")
    @org_required
    def tasks(org_id):
        rows = g.db.scalars(select(Task).where(Task.organization_id == org_id).order_by(Task.done, Task.id.desc()).limit(150)).all()
        projects_list = g.db.scalars(select(Project).where(Project.organization_id == org_id)).all()
        return render("tasks", tasks=rows, projects=projects_list)

    @app.post("/org/<int:org_id>/tasks")
    @org_required
    def add_task(org_id):
        pid = positive_id("project_id")
        if pid and (not (p := g.db.get(Project, pid)) or p.organization_id != org_id):
            abort(400)
        due = field("due", 10)
        try:
            due_at = datetime.strptime(due, "%Y-%m-%d") if due else None
        except ValueError:
            abort(400)
        try:
            organization_access(g.db, g.user.id, org_id, write=True)
        except Forbidden:
            abort(403)
        g.db.add(Task(organization_id=org_id, project_id=pid,
                      title=required("title", 240),
                      description=field("description", 5000), due_at=due_at))
        audit("task.create", "", org_id)
        g.db.commit()
        return redirect(url_for("tasks", org_id=org_id))

    @app.post("/org/<int:org_id>/tasks/<int:task_id>/toggle")
    @org_required
    def toggle_task(org_id, task_id):
        row = g.db.get(Task, task_id)
        if not row or row.organization_id != org_id:
            abort(404)
        row.done = not row.done
        audit("task.toggle", row.id, org_id)
        g.db.commit()
        return redirect(url_for("tasks", org_id=org_id))

    @app.route("/org/<int:org_id>/chat", methods=["GET", "POST"])
    @org_required
    def org_chat(org_id):
        if request.method == "POST":
            g.db.add(ChatMessage(organization_id=org_id, author_id=g.user.id, body=required("body", 6000)))
            audit("chat.post", "firm", org_id)
            g.db.commit()
            return redirect(url_for("org_chat", org_id=org_id))
        rows = g.db.scalars(select(ChatMessage).where(ChatMessage.organization_id == org_id, ChatMessage.project_id.is_(None)).order_by(ChatMessage.id.desc()).limit(100)).all()
        return render("chat", chat_messages=list(reversed(rows)), chat_target=url_for("org_chat", org_id=org_id), chat_label="Firemní chat")

    @app.route("/project/<int:project_id>/chat", methods=["GET", "POST"])
    @login_required
    def project_chat(project_id):
        p = project_or_403(project_id, write=request.method == "POST")
        g.project = p
        if g.db.scalar(select(Membership.id).where(
            Membership.organization_id == p.organization_id,
            Membership.user_id == g.user.id)):
            g.org = g.db.get(Organization, p.organization_id)
        if request.method == "POST":
            g.db.add(ChatMessage(organization_id=p.organization_id, project_id=p.id, author_id=g.user.id, body=required("body", 6000)))
            audit("chat.post", f"project:{p.id}", p.organization_id)
            g.db.commit()
            return redirect(url_for("project_chat", project_id=project_id))
        rows = g.db.scalars(select(ChatMessage).where(ChatMessage.organization_id == p.organization_id, ChatMessage.project_id == p.id).order_by(ChatMessage.id.desc()).limit(100)).all()
        return render("chat", chat_messages=list(reversed(rows)), chat_target=url_for("project_chat", project_id=project_id), chat_label="Projektový chat: " + p.name, project=p)

    @app.route("/org/<int:org_id>/mail")
    @org_required
    def mail(org_id):
        allboxes = g.db.scalars(select(Mailbox).where(Mailbox.organization_id == org_id).order_by(Mailbox.id)).all()
        boxes = []
        for b in allboxes:
            try:
                mailbox_or_403(b.id)
                boxes.append(b)
            except Exception as ex:
                if getattr(ex, "code", None) != 403:
                    raise
        box_id = request.args.get("box", type=int)
        selected = mailbox_or_403(box_id) if box_id else (boxes[0] if boxes else None)
        if selected and selected.organization_id != org_id:
            abort(403)
        rows = g.db.scalars(select(MailMessage).join(MailFolder, MailFolder.id == MailMessage.folder_id).where(MailMessage.mailbox_id == selected.id, MailMessage.uidvalidity == MailFolder.uidvalidity).order_by(MailMessage.id.desc()).limit(100)).all() if selected else []
        return render("mail", boxes=boxes, selected_box=selected, mail_rows=rows)

    @app.post("/org/<int:org_id>/mail/accounts")
    @org_admin
    def add_mailbox(org_id):
        password = request.form.get("password") or ""
        if not password or len(password) > 512:
            abort(400, description="Chybí poštovní heslo/token")
        imap_host, smtp_host = field("imap_host"), field("smtp_host")
        try:
            validate_mail_host(imap_host)
            validate_mail_host(smtp_host)
            encrypted = encrypt_password(password, app.config["MAIL_ENCRYPTION_KEY"])
        except (MailError, ValueError) as ex:
            flash(str(ex), "error")
            return redirect(url_for("mail_accounts"))
        smtp_port = positive_id("smtp_port") or 465
        if smtp_port not in (465, 587):
            abort(400, description="SMTP pouze 465 nebo 587")
        address = required("address")
        if g.db.scalar(select(Mailbox.id).where(Mailbox.organization_id == org_id,
                                                func.lower(Mailbox.address) == address.lower()).limit(1)):
            flash("Tato schránka již ve vybrané firmě existuje. Uprav její nastavení.", "error")
            return redirect(url_for("mail_accounts"))
        box = Mailbox(organization_id=org_id, owner_id=g.user.id, label=required("label", 120),
                      address=address, username=field("username") or address, smtp_username=field("smtp_username") or field("username") or address, imap_host=imap_host,
                      imap_port=993, smtp_host=smtp_host, smtp_port=smtp_port, credential=encrypted)
        g.db.add(box)
        audit("mailbox.create", box.address, org_id)
        g.db.commit()
        flash("Schránka uložena. Nyní ověř IMAP a SMTP.", "success")
        return redirect(url_for("edit_mailbox", org_id=org_id, box_id=box.id))

    @app.post("/org/<int:org_id>/mail/<int:box_id>/sync")
    @org_required
    def sync_mail(org_id, box_id):
        box = mailbox_or_403(box_id, manage=True)
        if box.organization_id != org_id:
            abort(403)
        try:
            count = sync_inbox(g.db, box, app.config["MAIL_ENCRYPTION_KEY"], limit=10)
            flash(f"Synchronizováno {count} nových hlaviček; žádné přílohy nebyly uloženy", "success")
        except MailError as ex:
            flash(str(ex), "error")
        return redirect(url_for("mail", org_id=org_id, box=box.id))

    @app.route("/org/<int:org_id>/mail/message/<int:message_id>")
    @org_required
    def mail_detail(org_id, message_id):
        msg = g.db.get(MailMessage, message_id)
        if msg is None:
            abort(404)
        box = mailbox_or_403(msg.mailbox_id)
        if box.organization_id != org_id:
            abort(403)
        if msg.moved:
            flash("Tato zpráva již byla na poštovním serveru přesunuta. Otevři cílovou složku.", "error")
            return redirect(url_for("mail_hub", box=box.id))
        folder = g.db.get(MailFolder, msg.folder_id)
        if folder is None or folder.mailbox_id != box.id:
            abort(404)
        show_images = request.args.get("images") == "1"
        warning = ("HTML a přílohy se načítají přímo z IMAP pouze po otevření."
                   " Přílohy ani těla e-mailů se neukládají do databáze; soubory až do 25 MB.")
        try:
            preview = preview_message(box, msg, app.config["MAIL_ENCRYPTION_KEY"],
                                      show_images=show_images, folder_name=folder.name)
            try:
                mailbox_access(g.db, g.user.id, box.id, manage=True)
                if not is_imap_read(msg):
                    set_server_flags(g.db, box, app.config["MAIL_ENCRYPTION_KEY"], [msg], "read")
            except Forbidden:
                warning += " Jen pro čtení: IMAP příznak není měněn."
            except MailError as ex:
                warning += " Změna \Seen selhala: " + str(ex)
        except MailError as ex:
            record_mail_incident("mail_preview_failed")
            preview, warning = None, str(ex)
        can_link, projs = writable_mail_projects(box)
        return render("mail-detail", message=msg, selected_box=box, preview=preview,
                      warning=warning, show_images=show_images, starred=r"\flagged" in (msg.flags or "").lower().split(),
                      mail_folder_id=folder.id, can_link=can_link, projects=projs)

    @app.post("/org/<int:org_id>/mail/message/<int:message_id>/link")
    @org_required
    def link_mail(org_id, message_id):
        msg = g.db.get(MailMessage, message_id)
        if msg is None:
            abort(404)
        box = mailbox_or_403(msg.mailbox_id)
        if box.organization_id != org_id:
            abort(403)
        mailbox_or_403(msg.mailbox_id, manage=True)
        folder = g.db.get(MailFolder, msg.folder_id)
        if msg.moved or folder is None or folder.mailbox_id != box.id or folder.uidvalidity != msg.uidvalidity:
            abort(404)
        raw = request.form.get("project_id")
        if raw is None or (raw and (not raw.isascii() or not raw.isdigit() or len(raw)>18 or int(raw)<=0)):
            abort(400)
        pid = int(raw) if raw else None
        if pid:
            project_or_403(pid, write=True)
        # Legacy client link is deliberately left intact; UI changes only the project.
        msg.project_id = pid
        audit("mail.link", msg.id, org_id)
        g.db.commit()
        return redirect(url_for("mail_detail", org_id=org_id, message_id=message_id))

    @app.post("/org/<int:org_id>/mail/send")
    @org_required
    def mail_send(org_id):
        bid = positive_id("box_id")
        if bid is None:
            abort(400)
        box = mailbox_or_403(bid, send=True)
        if box.organization_id != org_id:
            abort(403)
        nonce = required("nonce", 80)
        if g.db.scalar(select(Outbound.id).where(Outbound.nonce == nonce)):
            flash("Tento pokus o odeslání již byl zpracován; zkontrolujte stav", "error")
            return redirect(url_for("mail", org_id=org_id, box=bid))
        recipient, subject = required("to", 500), required("subject", 500)
        body = required("body", 100000)
        row = Outbound(nonce=nonce, mailbox_id=bid, author_id=g.user.id, recipient=recipient, subject=subject, state="sending")
        g.db.add(row)
        audit("mail.send.request", nonce, org_id)
        g.db.commit()  # Idempotency guard BEFORE sending (avoid blind retries)
        try:
            send_plain(box, app.config["MAIL_ENCRYPTION_KEY"], recipient, subject, body)
            row.state, row.sent_at = "sent", now()
            audit("mail.send.ok", nonce, org_id)
            flash("Zpráva byla předána SMTP serveru", "success")
        except MailError:
            row.state = "uncertain"
            audit("mail.send.uncertain", nonce, org_id)
            flash("Odeslání není potvrzené. Před opakováním zkontrolujte složku Odeslané.", "error")
        g.db.commit()
        return redirect(url_for("mail", org_id=org_id, box=bid))

    @app.route("/org/<int:org_id>/settings")
    @org_required
    def settings(org_id):
        m = organization_access(g.db, g.user.id, org_id)
        is_admin = m.role in ("owner", "admin")
        members = g.db.execute(select(Membership, User).join(User, Membership.user_id == User.id).where(Membership.organization_id == org_id)).all() if is_admin else []
        boxes = g.db.scalars(select(Mailbox).where(Mailbox.organization_id == org_id)).all() if is_admin else []
        return render("settings", membership=m, is_admin=is_admin, members=members, boxes=boxes)

    def connection_check_schema_ready():
        """Allow account settings to survive a code-first deploy until upgrade-db."""
        try:
            return inspect(g.db.get_bind()).has_table("mailbox_connection_checks")
        except Exception:
            return False

    @app.route("/org/<int:org_id>/mail/<int:box_id>/edit", methods=["GET", "POST"])
    @org_admin
    def edit_mailbox(org_id, box_id):
        box = mailbox_or_403(box_id, manage=True)
        if box.organization_id != org_id:
            abort(403)
        if request.method == "GET":
            ready = connection_check_schema_ready()
            connection = g.db.scalar(select(MailboxConnectionCheck).where(
                MailboxConnectionCheck.mailbox_id == box.id)) if ready else None
            return render("mailbox-edit", box=box, connection_check=connection,
                          connection_ready=ready, credential_ok=mailbox_credential_ok(box),
                          google_available=google_mail.configured(), google_active=google_mail.is_oauth(box),
                          signature_preview=clean_signature(box.signature_html or ""))
        password = request.form.get("password", "")
        try:
            sanitized_signature = clean_signature(request.form.get("signature_html", ""))
        except ValueError as ex:
            flash(str(ex), "error")
            return redirect(url_for("edit_mailbox", org_id=org_id, box_id=box_id))
        if len(password) > 512:
            abort(400, description="Příliš dlouhé heslo")
        address = required("address")
        username = required("username")
        imap_host, smtp_host = required("imap_host"), required("smtp_host")
        try:
            validate_mail_host(imap_host)
            validate_mail_host(smtp_host)
            encrypted = encrypt_password(password, app.config["MAIL_ENCRYPTION_KEY"]) if password else None
        except (MailError, ValueError) as ex:
            flash(str(ex), "error")
            return redirect(url_for("edit_mailbox", org_id=org_id, box_id=box_id))
        smtp_port = positive_id("smtp_port") or 465
        if smtp_port not in (465, 587):
            abort(400, description="SMTP pouze 465 nebo 587")
        if google_mail.is_oauth(box) and not password and (
            address.lower() != box.address.lower() or username.lower() != address.lower() or
            (field("smtp_username") or username).lower() != address.lower() or
            imap_host.lower() != "imap.gmail.com" or smtp_host.lower() != "smtp.gmail.com"):
            flash("Google OAuth je vázán na původní Gmail účet a servery. Nejdříve obnov způsob přihlášení.", "error")
            return redirect(url_for("edit_mailbox", org_id=org_id, box_id=box_id))
        changed_identity = (address.lower() != box.address.lower() or
                            username != box.username or imap_host != box.imap_host)
        if changed_identity and g.db.scalar(select(MailMessage.id).where(
            MailMessage.mailbox_id == box.id).limit(1)):
            flash("Schránka již obsahuje indexované zprávy. Kvůli ochraně jejich vazeb nelze měnit adresu, IMAP server ani IMAP login. Lze změnit SMTP a heslo.", "error")
            return redirect(url_for("edit_mailbox", org_id=org_id, box_id=box_id))
        smtp_changed = (box.smtp_host != smtp_host or
                        box.smtp_username != (field("smtp_username") or username) or
                        box.smtp_port != smtp_port)
        box.label = required("label", 120)
        if "signature_html" in request.form:
            box.signature_html = sanitized_signature
        box.address = address
        box.username = username
        box.smtp_username = field("smtp_username") or username
        box.imap_host = imap_host
        box.smtp_host = smtp_host
        box.smtp_port = smtp_port
        if encrypted is not None:
            box.credential = encrypted
        if changed_identity or encrypted is not None:
            box.status, box.sync_error = "not_synced", ""
            box.last_sync = None
            box.server_message_count = None
        if (changed_identity or encrypted is not None or smtp_changed) and connection_check_schema_ready():
            checked = g.db.scalar(select(MailboxConnectionCheck).where(
                MailboxConnectionCheck.mailbox_id == box.id))
            if checked:
                g.db.delete(checked)  # Old successful check cannot verify new settings.
        audit("mailbox.update", str(box.id), org_id)
        g.db.commit()
        flash("Nastavení schránky uloženo. Heslo bylo změněno jen při jeho zadání.", "success")
        return redirect(url_for("edit_mailbox", org_id=org_id, box_id=box_id))

    @app.post("/org/<int:org_id>/mail/<int:box_id>/google")
    @org_admin
    def google_mail_start(org_id, box_id):
        box = mailbox_or_403(box_id, manage=True)
        if box.organization_id != org_id:
            abort(403)
        try:
            state, verifier, destination = google_mail.start(box)
        except (google_mail.GoogleOAuthError, ValueError) as ex:
            record_mail_incident("gmail_oauth_start_failed")
            flash(str(ex) if isinstance(ex,google_mail.GoogleOAuthError) else "Google OAuth není nakonfigurováno.", "error")
            return redirect(url_for("edit_mailbox", org_id=org_id, box_id=box_id))
        session["gmail_oauth"] = {"state":state, "verifier":verifier, "uid":g.user.id,
                                 "org":org_id, "box":box_id, "expires":time()+600,
                                 "credential_sha":hashlib.sha256(box.credential.encode()).hexdigest()}
        return redirect(destination, code=303)

    @app.get("/mail/google/callback")
    @login_required
    def google_mail_callback():
        pending = session.pop("gmail_oauth", None)
        state = request.args.get("state","")
        if not isinstance(pending,dict) or pending.get("uid") != g.user.id or pending.get("expires",0) < time() or not state.isascii() or not secrets.compare_digest(pending.get("state",""), state):
            record_mail_incident("gmail_oauth_state_failed")
            abort(400, description="Google autorizace vypršela nebo nesouhlasí. Zopakuj připojení.")
        org_id, box_id = pending["org"], pending["box"]
        try:
            organization_access(g.db, g.user.id, org_id, admin=True)
        except Forbidden:
            abort(403)
        box = mailbox_or_403(box_id, manage=True)
        if box.organization_id != org_id:
            abort(403)
        destination = url_for("edit_mailbox", org_id=org_id, box_id=box_id)
        if request.args.get("error") or not request.args.get("code"):
            record_mail_incident("gmail_oauth_denied")
            flash("Google autorizace nebyla dokončena. Dosavadní údaje zůstaly zachované.", "error")
            return redirect(destination, code=303)
        if hashlib.sha256(box.credential.encode()).hexdigest() != pending["credential_sha"]:
            flash("Přístupové údaje se mezitím změnily. Zopakuj autorizaci.", "error")
            return redirect(destination, code=303)
        try:
            refresh = google_mail.exchange(request.args["code"], pending["verifier"], box)
            box.credential = google_mail.PREFIX + encrypt_password(refresh, app.config["MAIL_ENCRYPTION_KEY"])
        except (google_mail.GoogleOAuthError, MailError, ValueError) as ex:
            record_mail_incident("gmail_oauth_exchange_failed")
            flash(str(ex) if isinstance(ex,(google_mail.GoogleOAuthError,MailError)) else "Google údaje se nepodařilo bezpečně uložit.", "error")
            return redirect(destination, code=303)
        box.status, box.sync_error = "not_synced", ""
        if connection_check_schema_ready():
            check = g.db.scalar(select(MailboxConnectionCheck).where(MailboxConnectionCheck.mailbox_id == box.id))
            if check:
                g.db.delete(check)
        audit("mailbox.google_authorized", box.id, org_id)
        g.db.commit()
        flash("Google účet autorizován. Ověř IMAP a SMTP.", "success")
        return redirect(destination, code=303)

    @app.post("/org/<int:org_id>/mail/<int:box_id>/check")
    @org_admin
    def check_mailbox_connection(org_id, box_id):
        box = mailbox_or_403(box_id, manage=True)
        if box.organization_id != org_id:
            abort(403)
        if not connection_check_schema_ready():
            flash("Nejdříve spusťte databázovou migraci upgrade-db. "
                  "Ověření spojení nebylo spuštěno.", "error")
            return redirect(url_for("edit_mailbox",org_id=org_id,box_id=box_id))
        # An explicit user action, not background polling or a sent test email.
        imap_ok, imap_detail = verify_imap_connection(
            box, app.config["MAIL_ENCRYPTION_KEY"])
        smtp_ok, smtp_detail = verify_smtp_connection(
            box, app.config["MAIL_ENCRYPTION_KEY"])
        check = g.db.scalar(select(MailboxConnectionCheck).where(
            MailboxConnectionCheck.mailbox_id == box.id))
        if check is None:
            check = MailboxConnectionCheck(mailbox_id=box.id)
            g.db.add(check)
        check.imap_ok, check.smtp_ok = bool(imap_ok), bool(smtp_ok)
        check.imap_detail = imap_detail[:240]
        check.smtp_detail = smtp_detail[:240]
        check.checked_at = now()
        audit("mailbox.connection_check",
              f"mailbox={box.id};imap={int(imap_ok)};smtp={int(smtp_ok)}",org_id)
        g.db.commit()
        flash(("IMAP ověřen" if imap_ok else "IMAP neověřen") +
              " · " + ("SMTP ověřen" if smtp_ok else "SMTP neověřen") +
              ". Nebyl odeslán žádný e-mail.", "success" if imap_ok and smtp_ok else "error")
        return redirect(url_for("edit_mailbox", org_id=org_id, box_id=box_id))

    @app.post("/org/<int:org_id>/members")
    @org_admin
    def add_member(org_id):
        email = required("email").lower()
        role = field("role", 20)
        if role not in ("member", "admin"):
            abort(400)
        user = g.db.scalar(select(User).where(User.email == email, User.active.is_(True)))
        if not user:
            flash("Uživatel nemá účet. Superadmin jej může vytvořit v konzoli.", "error")
            return redirect(url_for("settings", org_id=org_id))
        row = g.db.scalar(select(Membership).where(Membership.organization_id == org_id, Membership.user_id == user.id))
        if row and row.role == "owner":
            abort(400, description="Nelze měnit vlastníka")
        if row:
            row.role = role
        else:
            g.db.add(Membership(organization_id=org_id, user_id=user.id, role=role))
        audit("member.grant", f"user={user.id} role={role}", org_id)
        g.db.commit()
        return redirect(url_for("settings", org_id=org_id))

    @app.get("/internal/ops/manifest")
    def ops_manifest():
        """Authenticated, redacted operational manifest; URL alone grants no access."""
        admin_session = bool(g.user and g.user.superadmin)
        machine = verify_bearer(request.headers.get("Authorization", ""),
                                app.config.get("EMA_OPS_MANIFEST_TOKEN_SHA256", ""))
        if not admin_session and not machine:
            abort(403)
        report = collect_ops(g.db, Path(__file__).resolve().parent.parent)
        response = app.json.response(report)
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
        response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        response.headers["Vary"] = "Cookie, Authorization"
        if admin_session and request.args.get("download") == "1":
            response.headers["Content-Disposition"] = 'attachment; filename="ema-ops-manifest.json"'
        return response

    @app.post("/superadmin/intelligence/connect")
    @admin_required
    def intelligence_connect():
        if not inspect(g.db.get_bind()).has_table("ai_engine_connections"):
            flash("Nejdříve proveď upgrade-db.", "error")
            return redirect(url_for("superadmin")+"#ops-intelligence")
        try:
            encrypted = seal_connector_key(request.form.get("api_key", ""),
                                          app.config["MAIL_ENCRYPTION_KEY"])
        except AssistantError as ex:
            flash(str(ex), "error")
            return redirect(url_for("superadmin")+"#ops-intelligence")
        row = engine_connection()
        if row is None:
            row = AIEngineConnection(id=1, encrypted_key=encrypted)
            g.db.add(row)
        else:
            row.encrypted_key = encrypted
        row.verified, row.checked_at, row.check_status = False, None, "not_tested"
        row.updated_at = now()
        audit("ai_engine.key_saved", "platform")
        g.db.commit()
        flash("Klíč bezpečně uložen. Nyní jej ověř.", "success")
        return redirect(url_for("superadmin")+"#ops-intelligence")

    @app.post("/superadmin/intelligence/verify")
    @admin_required
    def intelligence_verify():
        row = engine_connection()
        if row is None:
            flash("Nejdříve ulož přístupový klíč.", "error")
            return redirect(url_for("superadmin")+"#ops-intelligence")
        from .mail_service import decrypt_password
        try:
            key = decrypt_password(row.encrypted_key, app.config["MAIL_ENCRYPTION_KEY"])
            verify_connector_key(key, app.config["EMA_AI_ENGINE_BASE_URL"])
        except (AssistantError, MailError, ValueError):
            row.verified, row.check_status = False, "failed"
            flash("Ověření selhalo. Zkontroluj kredity, klíč a dostupnost AI Engine.", "error")
        else:
            row.verified, row.check_status = True, "ok"
            flash("AI Engine ověřen skutečným autorizovaným požadavkem.", "success")
        row.checked_at = now()
        g.db.commit()
        return redirect(url_for("superadmin")+"#ops-intelligence")

    @app.post("/superadmin/intelligence/chat-pair")
    @admin_required
    def intelligence_chat_pair():
        try:
            fresh_integration.pair_with_chat(field("pair_code",128),g.db)
        except (ValueError,AssistantError) as exc:
            flash(str(exc),"error")
        except Exception:
            flash("Fresh Chat není dostupný.","error")
        else:
            audit("fresh_chat.pair","ema")
            g.db.commit()
            flash("Ema spárována. Uživatelé mají chat automaticky podle oprávnění.","success")
        return redirect(url_for("superadmin")+"#ops-chat")

    @app.route("/superadmin")
    @admin_required
    def superadmin():
        users = g.db.scalars(select(User).order_by(User.id.desc()).limit(100)).all()
        orgs = g.db.scalars(select(Organization).order_by(Organization.id.desc()).limit(100)).all()
        # A partial schema upgrade must not make the console itself crash
        # before it can display which diagnostic tables are missing.
        ops = collect_ops(g.db, Path(__file__).resolve().parent.parent)
        ai_settings = engine_connection()
        total_messages = ops["counts"].get("indexed_mail_headers")
        total_mailboxes = ops["counts"].get("mailboxes")
        # Shared DB storage cannot be accurately attributed per tenant.
        return render("superadmin", users=users, all_orgs=orgs, total_messages=total_messages,
                      total_mailboxes=total_mailboxes, ops=ops, ai_settings=ai_settings,
                      database_size="Není dostupné bez samostatného měření")

    @app.post("/superadmin/users")
    @admin_required
    def add_user():
        email = required("email").lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            abort(400, description="Neplatná e-mailová adresa")
        password = request.form.get("password") or ""
        if len(password) < MIN_LOGIN_PASSWORD_LENGTH:
            abort(400, description="Heslo musí mít nejméně 11 znaků")
        g.db.add(User(email=email, name=required("name", 120), password_hash=generate_password_hash(password)))
        audit("user.create", email)
        try:
            g.db.commit()
        except IntegrityError:
            g.db.rollback()
            flash("Účet s tímto e-mailem už existuje", "error")
        return redirect(url_for("superadmin"))

    @app.post("/superadmin/users/<int:user_id>/toggle")
    @admin_required
    def toggle_user(user_id):
        row = g.db.get(User, user_id)
        if row is None or row.id == g.user.id:
            abort(400, description="Vlastní účet nelze pozastavit")
        row.active = not row.active
        audit("user.status", f"id={row.id} active={row.active}")
        g.db.commit()
        return redirect(url_for("superadmin"))

    @app.post("/superadmin/org/<int:org_id>/toggle")
    @admin_required
    def toggle_org(org_id):
        row = g.db.get(Organization, org_id)
        if not row:
            abort(404)
        row.active = not row.active
        audit("org.status", f"id={row.id} active={row.active}")
        g.db.commit()
        return redirect(url_for("superadmin"))

    @app.cli.command("init-db")
    def init_db():
        """Create V0.1 baseline schema; use migrations for future schema changes."""
        Base.metadata.create_all(engine)
        click.echo("EMA V0.1 schema ready")

    @app.cli.command("upgrade-db")
    def upgrade_db():
        """Add compatible columns and assistant table; preserve existing records."""
        try:
            applied = upgrade_schema(engine)
        except Exception as exc:
            raise click.ClickException(f"Upgrade failed: {exc}") from exc
        click.echo("EMA schema upgrade complete: " + (", ".join(applied) if applied else "no mailbox changes"))

    @app.cli.command("bootstrap-admin")
    def bootstrap_admin():
        """One-time superadmin, credentials from environment, never CLI args."""
        email = (os.getenv("EMA_BOOTSTRAP_EMAIL") or "").strip().lower()
        password = os.getenv("EMA_BOOTSTRAP_PASSWORD") or ""
        if not email or len(password) < MIN_LOGIN_PASSWORD_LENGTH:
            raise click.ClickException("Nastavte EMA_BOOTSTRAP_EMAIL a EMA_BOOTSTRAP_PASSWORD (min. 11 znaků)")
        db = SessionLocal()
        try:
            if db.scalar(select(User.id).where(User.email == email)):
                raise click.ClickException("Účet již existuje; neprovádím změnu role ani hesla")
            db.add(User(email=email, name="Superadmin", superadmin=True, password_hash=generate_password_hash(password)))
            db.commit()
            click.echo("Superadmin vytvořen")
        finally:
            db.close()

    @app.cli.command("ops-export")
    @click.option("--apply",is_flag=True,help="Write the private atomic operational manifest.")
    @click.option("--environment",type=click.Choice(["production","staging"]),required=True)
    def ops_export(apply, environment):
        from .operational_manifest import build, write
        root=Path(__file__).resolve().parent.parent
        with SessionLocal() as db:
            report=build(db,root,app.config,environment,check_feedback=True)
        if apply:
            write(root,report)
        click.echo(json.dumps(report,ensure_ascii=False,indent=2))

    @app.cli.command("ops-record-deploy")
    @click.option("--label", default="", type=str)
    def ops_record_deploy(label):
        """Record the actual currently deployed file fingerprint after Exon restart.

        No GitHub PR merge is auto-counted as deployment. One explicit CLI action
        on the real production application creates an auditable, deduplicated row.
        """
        if len(label) > 60 or (label and not re.fullmatch(r"[A-Za-z0-9 _.-]+", label)):
            raise click.ClickException("Povolena je krátká veřejná release poznámka bez tajných údajů.")
        db = SessionLocal()
        try:
            if not inspect(db.get_bind()).has_table("ops_deployments"):
                raise click.ClickException("Nejdříve spusťte upgrade-db.")
            identity = code_identity(Path(__file__).resolve().parent.parent)
            if identity["missing_files"]:
                raise click.ClickException("Na serveru chybí kontrolované zdrojové soubory; release neoznačuji jako nasazený.")
            latest = db.scalar(select(OpsDeployment).order_by(OpsDeployment.id.desc()).limit(1))
            if latest and latest.fingerprint == identity["source_fingerprint"]:
                click.echo("Nasazený obsah již je evidován, žádný nový záznam.")
                return
            row = OpsDeployment(
                sha=identity["deployed_commit"] or "",
                source=identity["commit_source"],
                fingerprint=identity["source_fingerprint"],
                label=label.strip(),
            )
            db.add(row)
            db.commit()
            click.echo("Nasazení zaznamenáno (otisk " + identity["source_fingerprint"][:16] + "…).")
        finally:
            db.close()

    @app.cli.command("sync-contacts")
    @click.option("--pages", default=3, type=click.IntRange(1, 10))
    def sync_contacts(pages):
        """For Exon cron: bounded source synchronization, no secrets in logs."""
        db = SessionLocal()
        ok, fail = 0, 0
        try:
            if not (inspect(db.get_bind()).has_table("contact_origins") and
                    inspect(db.get_bind()).has_table("fresh_core_sources")):
                raise click.ClickException("Nejdříve spusťte upgrade-db.")
            sources = db.scalars(select(FreshCoreSource).join(
                Organization, FreshCoreSource.organization_id == Organization.id
            ).where(Organization.active.is_(True)).order_by(FreshCoreSource.id).limit(100)).all()
            for row in sources:
                try:
                    totals, pending = synchronize_source(db, row,
                        app.config["MAIL_ENCRYPTION_KEY"], max_pages=pages)
                    db.commit()
                    ok += 1
                    click.echo(f"CRM source {row.id}: OK; new={totals['created']}; more={int(pending)}")
                except FreshCoreError as ex:
                    db.rollback()
                    src = db.get(FreshCoreSource, row.id)
                    if src:
                        src.last_error = str(ex)[:240]
                        db.commit()
                    fail += 1
                    click.echo(f"CRM source {row.id}: ERROR (detail v aplikaci)")
            click.echo(f"CRM sources: OK={ok}; errors={fail}")
            if fail:
                raise click.ClickException("Některé zdroje selhaly. Detaily jsou v CRM.")
        finally:
            db.close()

    @app.cli.command("check-fresh-key")
    @click.option("--user-id", type=int, default=1)
    def check_fresh_key(user_id):
        """Read-only preflight; never print API keys, service secrets or user email."""
        with SessionLocal() as db:
            user=db.get(User,user_id)
            if not user or not user.active:
                raise click.ClickException("Local user missing or inactive")
            click.echo("Local user: OK")
            if len(app.config["EMA_FRESH_WORK_SECRET"])<32:
                raise click.ClickException("EMA_FRESH_WORK_SECRET: missing or too short")
            click.echo("EMA_FRESH_WORK_SECRET: configured")
            try:
                row=db.get(AIEngineConnection,1)
                if row is not None:
                    key=reveal_connector_key(row,app.config["MAIL_ENCRYPTION_KEY"])
                elif user.email.lower() in {v.strip().lower() for v in app.config["EMA_AI_ALLOWED_EMAILS"].split(",") if v.strip()} and app.config["EMA_AI_ENGINE_API_KEY"]:
                    key=app.config["EMA_AI_ENGINE_API_KEY"]
                else:
                    raise AssistantError("Missing connector")
            except AssistantError:
                raise click.ClickException("Engine API connector: not verified/decryptable") from None
            click.echo("Engine API connector: locally readable")
            try:
                state=fresh_integration.central_health(app.config["EMA_AI_ENGINE_BASE_URL"],key)
            except fresh_integration.FreshKeyLinkError as exc:
                raise click.ClickException(exc.code+": "+str(exc)) from None
            click.echo("Fresh Key service authentication: OK")
            click.echo("Engine work enabled: "+str(bool(state.get("work_enabled"))))
            click.echo("Engine Ema origin configured: "+str(bool(state.get("origin_configured"))))
            if not state.get("work_enabled") or not state.get("origin_configured"):
                raise click.ClickException("Engine work configuration incomplete")

    @app.cli.command("mailbox-inventory")
    @click.option("--user-id", type=int, default=1)
    def mailbox_inventory(user_id):
        """Read-only LOCAL inventory. Never print keys or encrypted credentials."""
        with SessionLocal() as db:
            click.echo(f"Users: {db.scalar(select(func.count(User.id)))}")
            user = db.get(User, user_id)
            click.echo(f"User #{user_id}: " + ("active" if user and user.active else "missing/inactive"))
            for box in db.scalars(select(Mailbox).order_by(Mailbox.id)):
                org = db.get(Organization, box.organization_id)
                visible = False
                reason = "inactive/missing organization or user"
                if org and org.active and user and user.active:
                    try:
                        mailbox_access(db, user_id, box.id)
                        visible, reason = True, "authorized"
                    except Forbidden:
                        reason = "missing membership or mailbox grant"
                pref = db.scalar(select(MailboxView).where(MailboxView.mailbox_id==box.id, MailboxView.user_id==user_id))
                included = not pref or pref.included
                click.echo(f"#{box.id} {box.label} | {box.address} | org={box.organization_id} ({org.name if org else '-'}) | owner={box.owner_id} | visible={int(visible)} ({reason}) | combined={int(included)}")

    @app.cli.command("check-mail-credentials")
    def check_mail_credentials():
        """Read-only diagnostic; never output any credential or key."""
        key = app.config["MAIL_ENCRYPTION_KEY"]
        if not key:
            click.echo("MAIL_ENCRYPTION_KEY: missing")
            raise click.exceptions.Exit(1)
        from cryptography.fernet import Fernet
        try:
            Fernet(key.encode("ascii"))
        except (ValueError, UnicodeError):
            click.echo("MAIL_ENCRYPTION_KEY: invalid format")
            raise click.exceptions.Exit(1)
        click.echo("MAIL_ENCRYPTION_KEY: valid format")
        failed = False
        with SessionLocal() as db:
            for box in db.scalars(select(Mailbox).order_by(Mailbox.id)):
                try:
                    decrypt_mailbox_credential(box, key)
                    status = "decrypt OK"
                except Exception:
                    status = "decrypt FAILED"
                    failed = True
                click.echo(f"Mailbox #{box.id}: {status}")
            if inspect(db.get_bind()).has_table("ai_engine_connections"):
                row = db.get(AIEngineConnection, 1)
                if row is not None:
                    try:
                        reveal_connector_key(row, key)
                        status = "decrypt OK"
                    except Exception:
                        status = "decrypt FAILED"
                        failed = True
                    click.echo(f"Engine connector: {status}")
        if failed:
            raise click.exceptions.Exit(1)

    @app.cli.command("sync-mailboxes")
    @click.option("--limit", default=20, type=int)
    def sync_mailboxes(limit):
        """Bounded cron sync with a redacted attempt/result ledger."""
        db = SessionLocal()
        processed, failures = 0, 0
        run = None
        try:
            if inspect(db.get_bind()).has_table("ops_job_runs"):
                run = OpsJobRun(name="sync-mailboxes", state="running")
                db.add(run)
                db.commit()
            boxes = db.scalars(
                select(Mailbox).join(Organization)
                .where(Organization.active.is_(True))
                .order_by(Mailbox.id).limit(50)
            ).all()
            for box in boxes:
                try:
                    processed += sync_inbox(db, box, app.config["MAIL_ENCRYPTION_KEY"], limit=limit)
                    click.echo(f"Mailbox {box.id}: OK")
                except MailError:
                    failures += 1
                    db.rollback()
                    click.echo(f"Mailbox {box.id}: ERROR (no private details in logs)")
            click.echo(f"New headers: {processed}; failed mailboxes: {failures}")
            if run is not None:
                run.state = "partial" if failures else "ok"
                run.finished_at = now()
                run.processed, run.failed = processed, failures
                db.commit()
        except Exception:
            db.rollback()
            if run is not None:
                run = db.get(OpsJobRun, run.id)
                if run is not None:
                    run.state, run.finished_at = "failed", now()
                    run.processed, run.failed = processed, failures
                    db.commit()
            raise
        finally:
            db.close()

    return app