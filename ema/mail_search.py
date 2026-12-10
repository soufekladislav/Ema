"""Search live IMAP UID matches, then progressively index bounded header batches.
Only server-confirmed matches in successfully searched folders are returned.
Unavailable folders fall back to explicitly labeled cached header matches.
"""
from time import monotonic
from sqlalchemy import select, or_, and_, func
from .models import MailMessage, MailFolder
from .mail_service import _connect, MailError
from .mail_folders import _select, _discover_on_client, fetch_indexed_headers, is_trash_folder

def header_match(q):
    return or_(*(func.lower(field).contains(q.lower(), autoescape=True) for field in (
        MailMessage.sender, MailMessage.recipients, MailMessage.subject)))

def search_body(db, boxes, key, q, *, folder_id=None, all_folders=False, max_folders=24, max_seconds=12):
    """Default scope: current folder, or included INBOXes; explicit all excludes Trash.
    IMAP TEXT searches complete remote history in each selected folder; index up
    to 50 missing matching headers per folder per request, not MIME bodies.
    Counts are folder-message counts (Gmail labels may contain the same message).
    """
    clauses,warnings=[],[]
    state={"verified":[],"allowed":[],"remote_total":0,"pending":0,"complete":True}
    db.info["mail_search"]=state
    deadline=monotonic()+max_seconds
    checked=0
    def warn(box,reason):
        state["complete"]=False
        warnings.append(box.label+": "+reason)
    for box in boxes:
        client=None
        def scoped():
            folders=db.scalars(select(MailFolder).where(MailFolder.mailbox_id==box.id)
                .order_by((MailFolder.name!="INBOX"),MailFolder.id)).all()
            if all_folders:return [f for f in folders if not is_trash_folder(f)]
            if folder_id is not None:return [f for f in folders if f.id==folder_id]
            return [f for f in folders if f.name=="INBOX"]
        try:
            if folder_id is None and not db.scalar(select(MailFolder.id).where(
                    MailFolder.mailbox_id==box.id,MailFolder.name=="INBOX")):
                db.add(MailFolder(mailbox_id=box.id,name="INBOX"));db.commit()
            state["allowed"].extend(f.id for f in scoped())
            if checked>=max_folders or monotonic()>=deadline:
                warn(box,"časový limit hledání");continue
            client=_connect(box,key)
            if all_folders:
                try:
                    _discover_on_client(db,box,client);db.commit()
                except Exception:
                    db.rollback();warn(box,"seznam složek nebyl plně ověřen")
            folders=scoped()
            state["allowed"].extend(f.id for f in folders)
            if not folders:
                warn(box,"složky nejsou dostupné");continue
            for folder in folders:
                if checked>=max_folders or monotonic()>=deadline:
                    warn(box,"další složky nebyly prohledány");break
                checked+=1
                try:
                    validity,_=_select(client,folder)
                    if folder.uidvalidity!=validity:
                        folder.uidvalidity=validity
                        folder.last_uid=0
                    quoted='"'+q.replace("\\","\\\\").replace('"','\\"')+'"'
                    # imaplib UID SEARCH takes the literal CHARSET token, not search()'s None.
                    args=("CHARSET","UTF-8") if not q.isascii() else ()
                    status,data=client.uid("SEARCH",*args,"UNDELETED","TEXT",quoted.encode("utf-8"))
                    if status!="OK" or not data or not isinstance(data[0],bytes):
                        raise MailError("Server odmítl hledání obsahu")
                    parts=data[0].split()
                    if any(not v.isdigit() or int(v)<=0 for v in parts):
                        raise MailError("Server vrátil neplatné UID")
                    uids={int(v) for v in parts}
                    known=set(db.scalars(select(MailMessage.uid).where(
                        MailMessage.mailbox_id==box.id,MailMessage.folder_id==folder.id,
                        MailMessage.uidvalidity==validity,MailMessage.moved.is_(False))))
                    missing=sorted(uids-known,reverse=True)
                    saved=fetch_indexed_headers(db,box,folder,validity,missing[:50],client)
                    matched=sorted(uids & (known|saved))
                    db.commit()
                    state["verified"].append(folder.id)
                    state["remote_total"]+=len(uids)
                    state["pending"]+=len(uids)-len(matched)
                    if len(saved)!=len(missing[:50]):
                        warn(box,"některé zprávy se během hledání změnily")
                    for i in range(0,len(matched),500):
                        clauses.append(and_(MailMessage.folder_id==folder.id,
                            MailMessage.uidvalidity==validity,MailMessage.uid.in_(matched[i:i+500])))
                except Exception:
                    db.rollback()
                    warn(box,"některou složku nelze prohledat")
        except Exception:
            db.rollback()
            warn(box,"obsah není dostupný")
        finally:
            if client is not None:
                try:client.logout()
                except Exception:pass
    state["allowed"]=sorted(set(state["allowed"]))
    return clauses,list(dict.fromkeys(warnings))
