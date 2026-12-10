"""Explicit IMAP body search; MIME content is never stored in MariaDB."""
import re
from time import monotonic
from sqlalchemy import select, or_, and_, func
from .models import MailMessage, MailFolder
from .mail_service import _connect, quote_mailbox_name, MailError

def header_match(q):
    return or_(*(func.lower(field).contains(q.lower(), autoescape=True) for field in (
        MailMessage.sender, MailMessage.recipients, MailMessage.subject)))

def search_body(db, boxes, key, q, *, max_folders=24, max_seconds=12):
    """Match indexed messages by live server UID SEARCH TEXT. Report any incomplete scope."""
    clauses, warnings = [], []
    deadline = monotonic()+max_seconds
    checked = 0
    for box in boxes:
        folders = db.scalars(select(MailFolder).where(MailFolder.mailbox_id==box.id)
            .order_by((MailFolder.name!="INBOX"), MailFolder.id)).all()
        if not folders:
            warnings.append(box.label+": složky dosud nejsou načtené")
            continue
        if checked>=max_folders or monotonic()>=deadline:
            warnings.append(box.label+": časový limit hledání")
            continue
        client = None
        try:
            client = _connect(box,key)
            for folder in folders:
                if checked>=max_folders or monotonic()>=deadline:
                    warnings.append(box.label+": další složky nebyly prohledány")
                    break
                checked+=1
                try:
                    status,_ = client.select(quote_mailbox_name(folder.name),readonly=True)
                    validity=client.response("UIDVALIDITY")[1]
                    if status!="OK" or not validity or int(validity[0])!=folder.uidvalidity:
                        raise MailError("Složku je třeba obnovit")
                    quoted='"'+q.replace("\\","\\\\").replace('"','\\"')+'"'
                    args=("CHARSET","UTF-8") if not q.isascii() else ()
                    status, data = client.uid("SEARCH",*args,"UNDELETED","TEXT",quoted.encode("utf-8"))
                    if status!="OK" or not data:
                        raise MailError("Server odmítl hledání obsahu")
                    uids={int(v) for v in (data[0] or b"").split() if v.isdigit()}
                    if not uids:
                        continue
                    # Restrict to indexed rows and current UIDVALIDITY, never materialize bodies.
                    known=set(db.scalars(select(MailMessage.uid).where(
                        MailMessage.mailbox_id==box.id,MailMessage.folder_id==folder.id,
                        MailMessage.uidvalidity==folder.uidvalidity,MailMessage.moved.is_(False))))
                    matched=sorted(uids & known)
                    if uids-known:
                        warnings.append(box.label+": některé výsledky ještě nejsou indexované")
                    for i in range(0,len(matched),500):
                        clauses.append(and_(MailMessage.folder_id==folder.id,
                            MailMessage.uidvalidity==folder.uidvalidity,
                            MailMessage.uid.in_(matched[i:i+500])))
                except Exception:
                    warnings.append(box.label+": některou složku nelze prohledat")
        except Exception:
            warnings.append(box.label+": obsah není dostupný")
        finally:
            if client is not None:
                try: client.logout()
                except Exception: pass
    return clauses, list(dict.fromkeys(warnings))
