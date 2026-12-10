"""Fresh Chat host pilot and Ema-owned work API. Disabled by default.
The Chat host secret cannot execute writes. Only the distinct Engine service
can submit approved work requests, and Ema enforces its own local ACL.
"""
import hashlib
import json
import re
import secrets
import uuid
import click
from urllib.error import HTTPError
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from flask import Blueprint, current_app, g, request, session, jsonify, Response
from sqlalchemy import select, or_, and_, func, delete, inspect
from sqlalchemy.exc import IntegrityError
from .models import (User, Organization, Membership, Project, ProjectGrant, Task,
                     FreshChatSession, FreshWorkReceipt, AssistantThread, AssistantTurn,
                     Audit, now)
from .security import Forbidden, organization_access, project_access
from .ai_connection import AssistantError, application_engine_key
from sqlalchemy.orm import Session

bp = Blueprint("fresh_integration", __name__)
CHAT_ORIGIN = "https://chat.freshcrackers.cz"
SERVICE_ENDPOINTS = {"fresh_integration.context", "fresh_integration.account", "fresh_integration.work"}
MODULES = {"home", "mail_hub", "mail_detail", "compose_mail", "database_hub",
           "task_hub", "project_hub", "project_detail", "account_hub", "superadmin"}


def digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def enabled(user):
    cfg = current_app.config
    ids = {x.strip() for x in cfg.get("EMA_FRESH_CHAT_USER_IDS", "").split(",") if x.strip()}
    return bool(user and user.active and cfg.get("EMA_FRESH_CHAT_ENABLED")
                and (not ids or str(user.id) in ids) and len(cfg.get("EMA_FRESH_CHAT_SECRET", "")) >= 32)


def check_service(config_name):
    key = current_app.config.get(config_name, "")
    supplied = request.headers.get("Authorization", "")
    return len(key) >= 32 and secrets.compare_digest(supplied, "Bearer " + key)


def parse_id(value, optional=False):
    if optional and value in (None, ""):
        return None
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]{0,9}", str(value)):
        raise ValueError("Invalid local reference")
    return int(value)


def scope(db, uid, oid=None, pid=None):
    user = db.get(User, uid)
    if not user or not user.active:
        raise Forbidden("Inactive user")
    memberships = db.execute(select(Membership.organization_id, Membership.role)
        .join(Organization).where(Membership.user_id == uid, Organization.active.is_(True))).all()
    grants = db.execute(select(ProjectGrant.project_id, ProjectGrant.role)
        .join(Project).join(Organization, Project.organization_id == Organization.id)
        .where(ProjectGrant.user_id == uid, Organization.active.is_(True))).all()
    org_ids = {row[0] for row in memberships}
    grant_ids = {row[0] for row in grants}
    projects = db.scalars(select(Project).join(Organization)
        .where(Organization.active.is_(True), or_(Project.organization_id.in_(org_ids), Project.id.in_(grant_ids)))
        .order_by(Project.id)).all()
    all_projects = [(p.id, p.organization_id) for p in projects]
    if pid:
        p = project_access(db, uid, pid)
        if oid is not None and p.organization_id != oid:
            raise Forbidden("Wrong organization")
        projects = [p]
    elif oid:
        organization_access(db, uid, oid)
        projects = [p for p in projects if p.organization_id == oid]
    scoped_orgs = org_ids if oid is None else org_ids & {oid}
    # A project guest must not see unrelated company-wide tasks.
    project_pairs = [and_(Task.project_id == p.id, Task.organization_id == p.organization_id) for p in projects]
    if not pid:
        project_pairs.append(and_(Task.project_id.is_(None), Task.organization_id.in_(scoped_orgs)))
    predicate = or_(*project_pairs) if project_pairs else Task.id == -1
    rev = digest(json.dumps([uid, sorted([tuple(x) for x in memberships]),
        sorted([tuple(x) for x in grants]), all_projects], separators=(",", ":")))
    return projects, predicate, rev


def task_json(t):
    return dict(id=t.id, organization_id=t.organization_id, project_id=t.project_id,
        title=t.title, description=t.description or "", due_date=t.due_at.date().isoformat() if t.due_at else None,
        done=bool(t.done), href="/tasks?task=" + str(t.id))


def snapshot(db, uid, oid, pid):
    projects, predicate, rev = scope(db, uid, oid, pid)
    count = db.scalar(select(func.count(Task.id)).where(predicate, Task.done.is_(False)))
    tasks = db.scalars(select(Task).where(predicate, Task.done.is_(False))
        .order_by(Task.due_at.is_(None), Task.due_at, Task.id).limit(25)).all()
    rows = [dict(id=p.id, organization_id=p.organization_id, name=p.name[:120]) for p in projects[:20]]
    out = dict(projects=rows, open_tasks_count=count, projects_truncated=len(projects)>len(rows),
        open_tasks=[dict(task_json(t), title=t.title[:120], description=(t.description or "")[:120]) for t in tasks],
        tasks_truncated=count>len(tasks))
    while len(json.dumps(out, ensure_ascii=False).encode())>15000 and out["open_tasks"]:
        out["open_tasks"].pop()
        out["tasks_truncated"]=True
    return out, rev


def revoke(db, uid, group=None, all_sessions=False):
    if (group or all_sessions) and inspect(db.get_bind()).has_table("fresh_chat_sessions"):
        stmt=delete(FreshChatSession).where(FreshChatSession.user_id == uid)
        if not all_sessions:
            stmt=stmt.where(FreshChatSession.group_hash == digest(group))
        db.execute(stmt)
        db.commit()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def engine_sso(base,key,path,payload):
    # The existing Ema Engine connector authenticates the application.
    if base.rstrip("/")!="https://aiengine.freshcrackers.cz" or path not in ("exchange","bind"):
        raise ValueError("Neplatná adresa Fresh Key.")
    req=Request(base.rstrip("/")+"/v1/fresh-key/sso/"+path,data=json.dumps(payload).encode(),
        headers={"Authorization":"Bearer "+key,"X-Fresh-App":"ema","Content-Type":"application/json"},method="POST")
    try:
        with build_opener(NoRedirect()).open(req,timeout=12) as res:
            data=json.loads(res.read(16000))
        if not isinstance(data,dict) or data.get("ok") is not True:
            raise ValueError("Fresh Key operaci nepotvrdil.")
        return data
    except HTTPError as exc:
        raise ValueError("Fresh Key odmítl propojení (HTTP "+str(exc.code)+").") from None


FRESH_KEY_FAILURES = {
    "service_missing": "V Emě chybí EMA_FRESH_WORK_SECRET.",
    "service_mismatch": "Servisní klíče Emy a AI Engine se neshodují nebo nejsou nastavené.",
    "connector_invalid": "AI Engine odmítl API konektor Emy.",
    "connector_namespace": "API konektor není určený pro Emu nebo jde o klíč Fresh Chat.",
    "identity_mismatch": "Přihlášený účet Emy neodpovídá ověřenému Fresh účtu.",
    "code_invalid": "Připojovací kód je neplatný, již použitý nebo vypršel.",
    "binding_conflict": "Účet je již propojen s jinou identitou; ověř existující vazby.",
    "engine_unavailable": "AI Engine není dostupný nebo nevrátil platnou odpověď.",
    "engine_key_missing": "API konektor Emy není ověřený nebo jej nelze rozšifrovat.",
}

class FreshKeyLinkError(ValueError):
    def __init__(self, code):
        self.code = code if code in FRESH_KEY_FAILURES else "engine_unavailable"
        super().__init__(FRESH_KEY_FAILURES[self.code])

def central_request(base,key,payload,path):
    if base.rstrip("/")!="https://aiengine.freshcrackers.cz":
        raise FreshKeyLinkError("engine_unavailable")
    service=current_app.config["EMA_FRESH_WORK_SECRET"]
    if len(service)<32:raise FreshKeyLinkError("service_missing")
    req=Request(base.rstrip("/")+"/v1/fresh-key/"+path,data=json.dumps(payload).encode(),
        headers={"Authorization":"Bearer "+key,"X-Fresh-App":"ema","X-Fresh-Work-Service":service,"Content-Type":"application/json"},method="POST")
    try:
        with build_opener(NoRedirect()).open(req,timeout=12) as res:
            data=json.loads(res.read(16000))
        if not isinstance(data,dict) or data.get("ok") is not True:
            raise FreshKeyLinkError("engine_unavailable")
        return data
    except HTTPError as exc:
        code = {401:"connector_invalid",403:"connector_namespace",409:"binding_conflict"}.get(exc.code,"engine_unavailable")
        try:
            error=json.loads(exc.read(4096))
            if error.get("error_code") in FRESH_KEY_FAILURES:
                code=error["error_code"]
        except (ValueError,TypeError,AttributeError,OSError):
            pass
        raise FreshKeyLinkError(code) from None
    except FreshKeyLinkError:
        raise
    except Exception:
        raise FreshKeyLinkError("engine_unavailable") from None

def central_link(base,key,payload):
    return central_request(base,key,payload,"central-link")

def central_health(base,key):
    return central_request(base,key,{},"ema/health")


def pair_with_chat(code,db):
    origin=current_app.config["EMA_FRESH_CHAT_HOST_ORIGIN"]
    key=current_app.config["EMA_FRESH_CHAT_SECRET"]
    parsed=urlsplit(origin)
    if (parsed.scheme!="https" or not parsed.hostname or not parsed.hostname.endswith(".freshcrackers.cz")
        or parsed.port not in (None,443) or origin!="https://"+parsed.netloc or parsed.username or parsed.password):
        raise ValueError("Nastav přesný HTTPS origin Emy.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{40,128}",key) or not re.fullmatch(r"[A-Za-z0-9_-]{40,128}",code):
        raise ValueError("Párovací kód nebo EMA_FRESH_CHAT_SECRET není platný.")
    engine_key=application_engine_key(db,current_app.config["MAIL_ENCRYPTION_KEY"])
    req=Request(CHAT_ORIGIN+"/v1/embed/pair",data=json.dumps(dict(app_code="ema",origin=origin,pair_code=code)).encode(),
        headers={"Authorization":"Bearer "+key,"X-Fresh-Engine-Key":engine_key,"Content-Type":"application/json"},method="POST")
    try:
        with build_opener(NoRedirect()).open(req,timeout=12) as res:
            data=json.loads(res.read(16000))
        if data.get("ok") is not True:raise ValueError("Fresh Chat párování nepotvrdil.")
    except HTTPError as exc:
        raise ValueError("Fresh Chat odmítl párování (HTTP "+str(exc.code)+"). Ověř origin, kód a verzi.") from None


@bp.cli.command("pair")
@click.option("--code",prompt="Jednorázový párovací kód",hide_input=True)
def pair_command(code):
    try:
        with Session(current_app.extensions["ema_engine"]) as db:
            pair_with_chat(code,db)
    except Exception as exc:
        raise click.ClickException(str(exc) if isinstance(exc,(ValueError,AssistantError)) else "Fresh Chat není dostupný.") from None
    click.echo("Ema spárována. Uživatelé se připojují automaticky.")


def request_grant(payload):
    key=current_app.config["EMA_FRESH_CHAT_SECRET"]
    req=Request(CHAT_ORIGIN+"/v1/embed/sessions", data=json.dumps(payload).encode(),
        headers={"Authorization":"Bearer "+key,"Content-Type":"application/json"}, method="POST")
    with build_opener(NoRedirect()).open(req, timeout=12) as res:
        return json.loads(res.read(16000))


@bp.post("/chat/bootstrap")
def bootstrap():
    if not enabled(g.user):
        return jsonify(error="Fresh Chat není povolen."),403
    body=request.get_json(silent=True) or {}
    origin=current_app.config["EMA_FRESH_CHAT_HOST_ORIGIN"]
    parsed=urlsplit(origin)
    if parsed.scheme!="https" or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        return jsonify(error="Chybí platný origin Emy."),503
    try:
        if not isinstance(body,dict) or not isinstance(body.get("context"),dict):
            raise ValueError()
        ctx=body["context"]
        nonce=body.get("nonce")
        if not isinstance(nonce,str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,190}",nonce):
            raise ValueError()
        pid=parse_id(ctx.get("project_id"),optional=True)
        oid=session.get("ema_firm_scope")
        if pid:
            p=project_access(g.db,g.user.id,pid)
            oid=p.organization_id
        scope(g.db,g.user.id,oid,pid)
        module=ctx.get("module") if ctx.get("module") in MODULES else "home"
    except (Forbidden,ValueError,TypeError):
        return jsonify(error="Pracovní kontext není dostupný."),403
    group=session.setdefault("fresh_chat_group",secrets.token_urlsafe(32))
    revoke(g.db,g.user.id,group)
    g.db.execute(delete(FreshChatSession).where(FreshChatSession.expires_at < now()))
    ref=secrets.token_urlsafe(48)
    g.db.add(FreshChatSession(ref_hash=digest(ref),group_hash=digest(group),user_id=g.user.id,
        organization_id=oid,project_id=pid,module=module,expires_at=now()+timedelta(minutes=16)))
    g.db.commit()
    payload=dict(app_code="ema",origin=origin,external_user_id=str(g.user.id),
        host_session_ref=ref,organization_id=str(oid) if oid else None,project_id=str(pid) if pid else None,
        module=module,resource_id=None,nonce=nonce,mode="drawer")
    try:
        result=request_grant(payload)
        if not isinstance(result.get("grant"),str):
            raise ValueError()
        return jsonify(grant=result["grant"])
    except HTTPError as exc:
        revoke(g.db,g.user.id,group)
        current_app.logger.warning("Fresh Chat bootstrap rejected: HTTP %s",exc.code)
        return jsonify(error="Fresh Chat odmítl připojení (HTTP "+str(exc.code)+"). Ověř párování a provozní API konektor."),503
    except Exception:
        revoke(g.db,g.user.id,group)
        current_app.logger.warning("Fresh Chat bootstrap unavailable")
        return jsonify(error="Fresh Chat nebo provozní konektor není dostupný."),503


@bp.post("/v1/chat/context")
def context():
    if not current_app.config.get("EMA_FRESH_CHAT_ENABLED") or not check_service("EMA_FRESH_CHAT_SECRET"):
        return jsonify(allowed=False),403
    body=request.get_json(silent=True) or {}
    try:
        if not isinstance(body,dict) or body.get("app_code")!="ema" or body.get("resource_id") is not None:
            raise Forbidden()
        ref=body.get("host_session_ref")
        if not isinstance(ref,str) or len(ref)>190:
            raise Forbidden()
        row=g.db.get(FreshChatSession,digest(ref))
        if not row or row.expires_at<=now() or not enabled(g.db.get(User,row.user_id)):
            raise Forbidden()
        if (parse_id(body.get("external_user_id"))!=row.user_id
            or parse_id(body.get("organization_id"),True)!=row.organization_id
            or parse_id(body.get("project_id"),True)!=row.project_id or body.get("module")!=row.module):
            raise Forbidden()
        data,revision=snapshot(g.db,row.user_id,row.organization_id,row.project_id)
        org=g.db.get(Organization,row.organization_id) if row.organization_id else None
        project=g.db.get(Project,row.project_id) if row.project_id else None
        engine_key=application_engine_key(g.db,current_app.config["MAIL_ENCRYPTION_KEY"])
        return jsonify(allowed=True,authorization_revision=revision,billing_key_hash=digest(engine_key),organization_label=org.name if org else "",
            project_label=project.name if project else "",module_label=row.module,
            scope_snapshot=data,snapshot_scope_wide=True)
    except (Forbidden,ValueError,TypeError,AssistantError):
        return jsonify(allowed=False),403


@bp.get("/chat/legacy-history")
def legacy_history():
    if not g.user:
        return jsonify(error="Přihlášení je vyžadováno."),401
    projects,_,_=scope(g.db,g.user.id)
    ids={p.id for p in projects}
    threads=g.db.scalars(select(AssistantThread).where(AssistantThread.user_id==g.user.id)).all()
    output=[]
    for t in threads:
        if t.project_id and t.project_id not in ids:
            continue
        turns=g.db.scalars(select(AssistantTurn).where(AssistantTurn.thread_id==t.id,AssistantTurn.user_id==g.user.id)
                           .order_by(AssistantTurn.id)).all()
        output.append(dict(title=t.title,project_id=t.project_id,messages=[dict(role=m.role,body=m.body,
            date=m.created_at.isoformat()) for m in turns]))
    return Response(json.dumps(output,ensure_ascii=False),mimetype="application/json",
        headers={"Content-Disposition":"attachment; filename=ema-history.json","Cache-Control":"no-store"})


@bp.post("/v1/fresh-key/account")
def account():
    if not check_service("EMA_FRESH_WORK_SECRET"):
        return jsonify(ok=False),403
    try:
        body=request.get_json(silent=True) or {}
        uid=parse_id(body.get("external_user_id"))
        user=g.db.get(User,uid)
        return jsonify(ok=True,registered=bool(user and user.active))
    except (ValueError,AttributeError):
        return jsonify(ok=False),400


def ensure_task_access(db, uid, oid, pid, write=True):
    if pid:
        p=project_access(db,uid,pid,write=write)
        if p.organization_id!=oid:
            raise Forbidden("Wrong organization")
    else:
        organization_access(db,uid,oid,write=write)


def task_values(args, task=None):
    title=args.get("title",task.title if task else "")
    description=args.get("description",task.description or "" if task else "")
    due=args.get("due_date",task.due_at.date().isoformat() if task and task.due_at else None)
    if not isinstance(title,str) or not title.strip() or len(title)>240 or not isinstance(description,str) or len(description)>5000:
        raise ValueError("Invalid task fields")
    if due is not None and (not isinstance(due,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",due)):
        raise ValueError("Invalid date")
    return title.strip(),description,datetime.strptime(due,"%Y-%m-%d") if due else None


@bp.post("/v1/fresh-key/work")
def work():
    # The Engine is the only authorized caller. A separate service key must be
    # configured explicitly; the Chat host secret is never accepted here.
    if not check_service("EMA_FRESH_WORK_SECRET"):
        return jsonify(ok=False,error="Unauthorized service"),403
    try:
        body=request.get_json(silent=True) or {}
        uid=parse_id(body.get("external_user_id"))
        actor=g.db.get(User,uid)
        if not actor or not actor.active:
            raise Forbidden()
        op=body.get("operation")
        args=body.get("arguments") or {}
        if not isinstance(args,dict):
            raise ValueError()
        if op=="projects.inventory":
            # Metadata only, for the previously verified Fresh Key identity.
            # Do not publish mail, tasks, description or other work data.
            if set(args)-{"offset"}:raise ValueError()
            offset=args.get("offset",0)
            if type(offset) is not int or not 0<=offset<=10000:raise ValueError()
            projects,_,_=scope(g.db,uid,None,None)
            memberships=dict(g.db.execute(select(Membership.organization_id,Membership.role)
                .where(Membership.user_id==uid)).all())
            grants=dict(g.db.execute(select(ProjectGrant.project_id,ProjectGrant.role)
                .where(ProjectGrant.user_id==uid)).all())
            rows=[]
            for p in projects:
                try:project_access(g.db,uid,p.id)
                except Forbidden:continue
                role=memberships.get(p.organization_id)
                if role=="owner":local_role="owner"
                elif role=="admin":local_role="manager"
                elif role=="member" or grants.get(p.id) in ("manager","editor"):local_role="editor"
                else:local_role="viewer"
                org=g.db.get(Organization,p.organization_id)
                rows.append(dict(id=p.id,name=p.name,organization_name=org.name,role=local_role))
            return jsonify(ok=True,items=rows[offset:offset+100],total=len(rows),offset=offset)
        if op in ("projects.list","tasks.list"):
            oid=parse_id(args.get("organization_id"),True)
            pid=parse_id(args.get("project_id"),True)
            projects,predicate,_=scope(g.db,uid,oid,pid)
            offset=args.get("offset",0)
            if type(offset) is not int or not 0<=offset<=100000:
                raise ValueError()
            if op=="projects.list":
                return jsonify(ok=True,items=[dict(id=p.id,organization_id=p.organization_id,name=p.name,href="/project/"+str(p.id)) for p in projects[offset:offset+100]],
                    total=len(projects),offset=offset)
            total=g.db.scalar(select(func.count(Task.id)).where(predicate))
            tasks=g.db.scalars(select(Task).where(predicate).order_by(Task.id).offset(offset).limit(50)).all()
            return jsonify(ok=True,items=[task_json(t) for t in tasks],total=total,offset=offset)
        if op not in ("tasks.create","tasks.update","tasks.complete") or body.get("approved") is not True:
            raise Forbidden("Approval required")
        rid=str(uuid.UUID(str(body.get("request_id"))))
        payload_hash=digest(json.dumps([uid,op,args],sort_keys=True,ensure_ascii=False,separators=(",",":")))
        old=g.db.get(FreshWorkReceipt,rid)
        if old:
            if old.user_id!=uid or old.payload_hash!=payload_hash:
                return jsonify(ok=False,error="Request ID conflict"),409
            t=g.db.get(Task,old.task_id)
            if not t:
                return jsonify(ok=False,error="Recorded task is unavailable"),409
            ensure_task_access(g.db,uid,t.organization_id,t.project_id)
            return jsonify(ok=True,task=task_json(t),replayed=True)
        if op=="tasks.create":
            oid=parse_id(args.get("organization_id"))
            pid=parse_id(args.get("project_id"),True)
            ensure_task_access(g.db,uid,oid,pid)
            title,desc,due=task_values(args)
            task=Task(organization_id=oid,project_id=pid,title=title,description=desc,due_at=due)
            g.db.add(task)
        else:
            task=g.db.get(Task,parse_id(args.get("task_id")))
            if not task:
                raise Forbidden()
            ensure_task_access(g.db,uid,task.organization_id,task.project_id)
            if op=="tasks.complete":
                task.done=True
            else:
                pid=parse_id(args.get("project_id",task.project_id),True)
                ensure_task_access(g.db,uid,task.organization_id,pid)
                task.title,task.description,task.due_at=task_values(args,task)
                task.project_id=pid
        g.db.flush()
        g.db.add(FreshWorkReceipt(request_id=rid,user_id=uid,payload_hash=payload_hash,task_id=task.id))
        g.db.add(Audit(actor_id=uid,organization_id=task.organization_id,action="fresh."+op,target=str(task.id)))
        g.db.commit()
        return jsonify(ok=True,task=task_json(task),replayed=False)
    except Forbidden:
        g.db.rollback()
        return jsonify(ok=False,error="Access or approval denied"),403
    except (ValueError,TypeError,AttributeError):
        g.db.rollback()
        return jsonify(ok=False,error="Invalid request"),400
    except IntegrityError:
        g.db.rollback()
        return jsonify(ok=False,error="Request already recorded; check receipt"),409
