"""Metadata-only Fresh operational export, consumed by the Engine local collector."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import json
import os
import tempfile
from sqlalchemy import inspect, select, func
from .models import Base, Mailbox, MailboxConnectionCheck, AIEngineConnection, Organization
from .ops import collect_ops
from . import fresh_feedback, fresh_integration
from .ai_connection import reveal_connector_key, verify_connector_key

def utc(value):
    if not value:
        return None
    if isinstance(value,str):
        try: value=datetime.fromisoformat(value.replace("Z","+00:00"))
        except ValueError: return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

def evidence(state, stamp=None):
    value=utc(stamp)
    return {"state":state,"checked_at":value.isoformat() if value else None}

def recent(stamp, now):
    value=utc(stamp)
    return bool(value and timedelta(0)<=now-value<=timedelta(days=1))

def mailbox_evidence(db, now):
    # All active mailboxes must have recent successful checks, not just one.
    active=select(Mailbox.id).join(Organization).where(Organization.active.is_(True))
    total=db.scalar(select(func.count()).select_from(active.subquery())) or 0
    if not total:
        return {key:evidence("not_configured") for key in ("imap","smtp")}
    rows=db.scalars(select(MailboxConnectionCheck).where(MailboxConnectionCheck.mailbox_id.in_(active))).all()
    result={}
    for key in ("imap","smtp"):
        fresh=[r for r in rows if recent(r.checked_at,now)]
        if any(not getattr(r,key+"_ok") for r in fresh):
            result[key]=evidence("failed",max(r.checked_at for r in fresh))
        elif len(fresh)==total:
            result[key]=evidence("verified",min(r.checked_at for r in fresh))
        else:
            result[key]=evidence("partial" if fresh else "unverified",min((r.checked_at for r in fresh),default=None))
    return result

def build(db, root, config, environment, check_feedback=True):
    now=datetime.now(timezone.utc)
    local=collect_ops(db,root)
    health=local["database"]
    findings=set()
    status=health["status"]
    db_state="failed" if status=="error" else "verified" if status in ("ok","warning") else "unverified"
    schema="unverified"
    integrations={"database":evidence(db_state,now),"imap":evidence("unverified"),"smtp":evidence("unverified"),
                  "engine":evidence("unverified"),"fresh_key":evidence("unverified"),"chat":evidence("unverified")}
    if db_state=="failed":
        findings.add("database_unavailable")
    else:
        try:
            inspector=inspect(db.get_bind())
            present=set(inspector.get_table_names())
            missing=set(Base.metadata.tables)-present
            incomplete=bool(missing)
            for table in Base.metadata.sorted_tables:
                if table.name in present:
                    actual={col["name"] for col in inspector.get_columns(table.name)}
                    incomplete |= bool(set(table.columns.keys())-actual)
            schema="partial" if incomplete else "verified"
            if incomplete: findings.add("schema_incomplete")
            if {"mailboxes","mailbox_connection_checks","organizations"}<=present:
                integrations.update(mailbox_evidence(db,now))
            if "ai_engine_connections" in present:
                conn=db.get(AIEngineConnection,1)
                if conn and conn.encrypted_key:
                    state=("verified" if conn.verified else "failed") if recent(conn.checked_at,now) else "unverified"
                    integrations["engine"]=evidence(state,conn.checked_at)
                    if conn.verified:
                        try:
                            key=reveal_connector_key(conn,config.get("MAIL_ENCRYPTION_KEY",""))
                            verify_connector_key(key,config["EMA_AI_ENGINE_BASE_URL"])
                            integrations["engine"]=evidence("verified",now)
                        except Exception:
                            integrations["engine"]=evidence("failed",now)
                        else:
                            try:
                                remote=fresh_integration.central_health(config["EMA_AI_ENGINE_BASE_URL"],key)
                                integrations["fresh_key"]=evidence("verified" if remote.get("work_enabled") and remote.get("origin_configured") else "partial",now)
                            except Exception:
                                integrations["fresh_key"]=evidence("failed",now)
                elif not config.get("EMA_AI_ENGINE_API_KEY"):
                    integrations["engine"]=evidence("not_configured")
        except Exception:
            db.rollback()
            findings.add("data_incomplete")
            schema="unverified"
    # Configuration is never proof of a functioning remote connector.
    if not config.get("EMA_FRESH_CHAT_ENABLED"):
        integrations["chat"]=evidence("not_configured")
    if integrations["engine"]["state"]=="not_configured":
        integrations["fresh_key"]=evidence("not_configured")
    feedback="unverified"
    if not os.getenv("KAREL_FEEDBACK_KEY") or not os.getenv("KAREL_FEEDBACK_URL"):
        feedback="not_configured"
    elif check_feedback:
        try:
            # Authenticated read, scoped to EMA. Never publish response contents.
            data=fresh_feedback.list_page("ema",{"admin":True},0)
            feedback="verified" if isinstance(data.get("records"),list) else "failed"
        except Exception:
            feedback="failed"
    integrations["fresh_feedback"]=evidence(feedback,now if check_feedback and feedback in ("verified","failed") else None)
    if any(v["state"]=="failed" for v in integrations.values()): findings.add("integration_failed")
    if any(v["state"] in ("partial","unverified","not_configured") for v in integrations.values()): findings.add("integration_unverified")
    jobs=local.get("sync_jobs",[])
    sync=next((j for j in jobs if j.get("name")=="sync-mailboxes"),None)
    if sync and sync.get("status") in ("error","failed","partial") and recent(sync.get("finished_at"),now): findings.add("sync_failed")
    if sync and sync.get("status")=="running" and utc(sync.get("started_at")) and now-utc(sync["started_at"])>timedelta(minutes=30): findings.add("queue_blocked")
    if any(recent(i.get("at"),now) for i in local.get("recent_incidents",[])): findings.add("log_errors")
    identity=local["deployed_code"]
    if identity.get("missing_files"): findings.add("data_incomplete")
    capabilities={k:"implemented" for k in ("email","imap","smtp","contacts","tasks","projects","authentication","user_management","search","pwa","diagnostics","database","background_jobs","fresh_feedback")}
    capabilities.update({"fresh_chat":"partial","fresh_key":"partial","work_api":"partial","calendar":"partial"})
    standards={"fresh-operational-manifest":"1.0.0","fresh-form":"1.0.0","fresh-feedback":"1.1.0","fresh-typography":"1.1.0","fresh-search-filter":"1.1.0","fresh-chat-host":"1.0.0"}
    # This is an implementation inventory, never a production acceptance claim.
    required={"fresh-form":("static/fresh-form-v1.js","static/fresh-form-v1.css"),
              "fresh-feedback":("ema/fresh_feedback.py","static/ema-menu-ux-v11.css","templates/fresh_feedback.html"),
              "fresh-typography":("static/fresh-typography-v1.css","static/ema-menu-ux-v11.css"),
              "fresh-search-filter":("static/mail-search.js","static/mail-search.css"),
              "fresh-chat-host":("ema/fresh_integration.py","static/library/fresh-widgets/v1/widgets.js"),
              "fresh-operational-manifest":("ema/operational_manifest.py",)}
    standards={k:v for k,v in standards.items() if all((Path(root)/p).is_file() for p in required[k])}
    return {"schema":"fresh.app.operations.v1","app":"ema","version":"1.1.1",
            "environment":environment,"generated_at":datetime.now(timezone.utc).isoformat(),
            "capabilities":capabilities,"integrations":integrations,"findings":sorted(findings),
            "database":db_state,"database_schema":schema,
            "source_commit":identity.get("deployed_commit"),"commit_source":identity.get("commit_source"),
            "source_fingerprint":identity.get("source_fingerprint"),"standards":standards}

def write(root, report):
    directory=Path(root)/"storage"
    if directory.is_symlink(): raise ValueError("Unsafe storage")
    directory.mkdir(mode=0o700,exist_ok=True)
    target=directory/"operational-manifest.json"
    if target.is_symlink(): raise ValueError("Unsafe manifest")
    fd,tmp=tempfile.mkstemp(prefix=".operations-",dir=directory)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as file:
            json.dump(report,file,ensure_ascii=False,indent=2)
            file.write("\n")
        os.replace(tmp,target)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)
    return target
