"""Bounded IMAP folder discovery, 50-header page fetch, and safe server-side MOVE.

The IMAP server owns message history. Only headers and folder references enter MariaDB.
"""
import base64
import re
import hashlib
from email.parser import BytesHeaderParser
from email.policy import default

from sqlalchemy import select, update, inspect
from .mail_service import MailError, _connect, parse_metadata, quote_mailbox_name
from .models import MailFolder, MailFolderView, MailMessage, now
from . import google_mail

PAGE_SIZE = 50
HEADER_REQUEST = "(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])"


def decode_modified_utf7(value):
    """Display IMAP modified UTF-7 names without changing server-side identifiers."""
    def convert(match):
        raw = match.group(1)
        if not raw:
            return "&"
        try:
            data = base64.b64decode(raw.replace(",", "/") + "=" * (-len(raw) % 4))
            return data.decode("utf-16-be")
        except (ValueError, UnicodeError):
            return match.group(0)
    return re.sub(r"&([A-Za-z0-9+,]*)-", convert, value)


def parse_list_line(line):
    """Parse common IMAP LIST syntax; do not trust names as filesystem paths."""
    if not isinstance(line, bytes) or len(line) > 4096:
        return None
    found = re.match(rb'^\(([^)]*)\)\s+(NIL|"(?:\\.|[^"])*")\s+(.+)$', line, re.I)
    if not found:
        return None
    flags = found.group(1).decode("ascii", "replace")[:180]
    if "\\noselect" in flags.lower():
        return None
    raw_name = found.group(3).strip()
    if raw_name.startswith(b'"') and raw_name.endswith(b'"'):
        raw_name = re.sub(rb'\\(.)', rb'\1', raw_name[1:-1])
    # Server encoded (modified UTF-7), safely usable with imaplib SELECT.
    try:
        name = raw_name.decode("ascii")
    except UnicodeDecodeError:
        return None
    if not name or len(name) > 190 or any(ch in name for ch in "\r\n\x00"):
        return None
    delim = found.group(2).decode("ascii", "replace").strip('"')[:10]
    return ("INBOX" if name.upper() == "INBOX" else name, flags, delim or "/")


def _discover_on_client(db, box, client):
    typ, data = client.list()
    if typ != "OK":
        raise MailError("IMAP server neposkytl seznam složek")
    found = []
    for row in (data or [])[:300]:
        folder = parse_list_line(row)
        if folder:
            found.append(folder)
    if not found:
        raise MailError("Server nevrátil žádné dostupné IMAP složky")
    current = {r.name: r for r in db.scalars(select(MailFolder).where(
        MailFolder.mailbox_id == box.id)).all()}
    for name, flags, delimiter in found:
        item = current.get(name)
        if item is None:
            item = MailFolder(mailbox_id=box.id, name=name, special_use=flags, delimiter=delimiter)
            db.add(item)
        else:
            item.special_use, item.delimiter = flags, delimiter
    db.flush()
    return len(found)


def discover_folders(db, box, key):
    """Explicit discovery. Does not delete previously indexed folders."""
    client = _connect(box, key)
    try:
        count = _discover_on_client(db, box, client)
        db.commit()
        return count
    except MailError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise MailError("Načtení seznamu složek selhalo") from None
    finally:
        try:
            client.logout()
        except Exception:
            pass


def available_folders(db, box):
    rows = db.scalars(select(MailFolder).where(MailFolder.mailbox_id == box.id)).all()
    return sorted(rows, key=lambda x: (x.name.upper() != "INBOX", decode_modified_utf7(x.name).casefold()))



def encode_modified_utf7(value):
    """Encode a newly entered Unicode folder leaf for IMAP4rev1 CREATE."""
    chunks, unicode_part = [], []

    def flush():
        if unicode_part:
            raw = "".join(unicode_part).encode("utf-16-be")
            chunks.append("&" + base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",") + "-")
            unicode_part.clear()

    for char in value:
        if char == "&":
            flush()
            chunks.append("&-")
        elif 0x20 <= ord(char) <= 0x7e:
            flush()
            chunks.append(char)
        else:
            unicode_part.append(char)
    flush()
    return "".join(chunks)


def create_server_folder(db, box, key, leaf, *, parent=None):
    """Create a real remote IMAP folder; persist *only* its indexed name/flags."""
    import unicodedata

    leaf = unicodedata.normalize("NFC", str(leaf or "")).strip()
    if (not 1 <= len(leaf) <= 80 or leaf in (".", "..") or
            leaf.upper() == "INBOX" or leaf.startswith(".") or
            any(ord(ch) < 32 or ord(ch) == 127 for ch in leaf) or
            any(ch in leaf for ch in ('/', '\\', '*', '%', '"'))):
        raise MailError("Název složky obsahuje nepovolené znaky nebo je neplatný.")
    if parent is not None and parent.mailbox_id != box.id:
        raise MailError("Nadřazená složka patří jiné schránce.")

    client = _connect(box, key)
    created = False
    try:
        typ, rows = client.list()
        if typ != "OK":
            raise MailError("IMAP server nevrátil seznam složek.")
        found = [parse_list_line(r) for r in (rows or [])[:300]]
        found = [item for item in found if item]
        if not found:
            raise MailError("Nelze ověřit složky na IMAP serveru.")
        present = {item[0] for item in found}
        if parent is not None and parent.name not in present:
            raise MailError("Nadřazená složka už na serveru neexistuje.")
        delimiter = parent.delimiter if parent else found[0][2]
        if not delimiter or len(delimiter) != 1 or delimiter in leaf:
            raise MailError("Název obsahuje oddělovač složek serveru.")
        full_name = (parent.name + delimiter if parent else "") + encode_modified_utf7(leaf)
        if len(full_name) > 190:
            raise MailError("Výsledná cesta složky je příliš dlouhá.")
        if full_name in present:
            raise MailError("Tato složka již na IMAP serveru existuje.")
        try:
            result, _ = client.create(quote_mailbox_name(full_name))
        except Exception:
            raise MailError("IMAP server nepotvrdil vytvoření složky. Zkontroluj seznam, než požadavek zopakuješ.") from None
        if result != "OK":
            raise MailError("IMAP server odmítl vytvoření složky.")
        created = True
        try:
            _discover_on_client(db, box, client)
            db.commit()
        except Exception:
            db.rollback()
            raise MailError("Složka vznikla na serveru, ale index se neobnovil. Použij Aktualizovat složky.") from None
        return db.scalar(select(MailFolder).where(
            MailFolder.mailbox_id == box.id, MailFolder.name == full_name))
    except MailError:
        if not created:
            db.rollback()
        raise
    finally:
        try:
            client.logout()
        except Exception:
            pass


def ordered_folders(db, box, user_id):
    """Per-user ordering is only a UI preference; IMAP hierarchy stays untouched."""
    rows = available_folders(db, box)
    if not inspect(db.get_bind()).has_table("mail_folder_views"):
        return rows
    view = {item.folder_id: item.position for item in db.scalars(
        select(MailFolderView).where(MailFolderView.user_id == user_id,
                                     MailFolderView.mailbox_id == box.id)).all()}
    return sorted(rows, key=lambda f: (
        0 if f.id in view else 1, view.get(f.id, 0),
        decode_modified_utf7(f.name).casefold(), f.id
    ))


def _select(client, folder):
    if folder.name == "INBOX":
        remote_name = "INBOX"
    else:
        remote_name = folder.name
    typ, info = client.select(quote_mailbox_name(remote_name), readonly=True)
    if typ != "OK":
        raise MailError("IMAP složku nelze otevřít")
    validity = client.response("UIDVALIDITY")[1]
    try:
        validity_id = int(validity[0]) if validity and validity[0] else 0
    except (ValueError, TypeError):
        validity_id = 0
    if validity_id <= 0:
        raise MailError("IMAP server neposkytuje UIDVALIDITY")
    return validity_id, int(info[0]) if info and info[0] is not None else 0


def search_uids(client, *criteria):
    typ,data=client.uid("SEARCH",None,*criteria)
    if typ!="OK" or not data or not isinstance(data[0],bytes):
        raise MailError("IMAP server nepotvrdil seznam UID")
    raw=data[0].split()
    if any(not x.isdigit() or int(x)<=0 for x in raw):
        raise MailError("IMAP server vrátil neplatné UID")
    return {int(x) for x in raw}

def reconcile_index(db,box,folder,validity,visible):
    """Only retire rows from a successful full UNDELETED search in this UID epoch."""
    removed=[]
    for msg in db.scalars(select(MailMessage).where(
        MailMessage.mailbox_id==box.id,MailMessage.folder_id==folder.id,
        MailMessage.uidvalidity==validity,MailMessage.moved.is_(False))):
        if msg.uid not in visible:
            msg.moved=True
            removed.append(msg.id)
    return removed

def update_inbox_counts(client,box,folder,visible):
    if folder.name!="INBOX":return
    box.server_message_count=len(visible)
    try:
        unseen=search_uids(client,"UNDELETED","UNSEEN")
        # A concurrent delivery may produce a different set. Don't publish a false exact count.
        box.server_unread_count=len(unseen) if unseen.issubset(visible) else None
    except Exception:
        box.server_unread_count=None
    box.server_counts_at=now()

def fetch_indexed_headers(db,box,folder,validity,selected,client):
    """Fetch only requested UIDs. Shared by normal pagination and full IMAP search."""
    if not selected:return set()
    typ,response=client.uid("FETCH",",".join(str(uid) for uid in selected),HEADER_REQUEST)
    if typ!="OK":raise MailError("IMAP server odmítl načtení hlaviček")
    uid_set=set(selected);saved=set()
    for item in response or []:
        if not isinstance(item,tuple) or len(item)<2 or not isinstance(item[0],bytes) or not isinstance(item[1],bytes):continue
        found=re.search(rb"\bUID\s+(\d+)\b",item[0],re.I)
        if not found:continue
        uid=int(found.group(1))
        if uid not in uid_set or uid in saved:continue
        msg=parse_metadata([item],uid,box.id,folder.id,validity)
        if r"\deleted" in (msg.flags or "").lower().split():continue
        existing=db.scalar(select(MailMessage).where(MailMessage.folder_id==folder.id,
            MailMessage.uidvalidity==validity,MailMessage.uid==uid))
        if existing:
            existing.flags=msg.flags
            existing.moved=False
        else:
            prior=None
            if msg.message_id:
                rows=db.scalars(select(MailMessage).where(MailMessage.mailbox_id==box.id,
                    MailMessage.folder_id!=folder.id,MailMessage.message_id==msg.message_id,
                    MailMessage.moved.is_(True)).limit(2)).all()
                if len(rows)==1:prior=rows[0]
            if prior:
                prior.folder_id,prior.uidvalidity,prior.uid=folder.id,validity,uid
                prior.moved,prior.flags=False,msg.flags
            else:db.add(msg)
        saved.add(uid)
    db.flush()
    return saved

def fetch_folder_page(db, box, key, folder, *, before_uid=None, limit=PAGE_SIZE):
    """Fetch exactly one bounded page of headers; cursor is the remote UID, not SQL offset."""
    if folder.mailbox_id != box.id:
        raise MailError("Složka nepatří této schránce")
    limit = max(1, min(int(limit), PAGE_SIZE))
    if before_uid is not None and (not isinstance(before_uid, int) or before_uid <= 0):
        raise MailError("Neplatná stránkovací pozice")
    client = _connect(box, key)
    stage = "LIST"
    try:
        # On first visit to a mailbox enumerate real server folders, once.
        if not db.scalar(select(MailFolder.id).where(
            MailFolder.mailbox_id == box.id, MailFolder.id != folder.id).limit(1)):
            try:
                _discover_on_client(db, box, client)
            except MailError:
                # Do not prevent INBOX reading on a server with broken LIST.
                pass
        stage = "SELECT"
        validity, total = _select(client, folder)
        if folder.uidvalidity != validity:
            folder.uidvalidity=validity
            folder.last_uid=0
        stage="SEARCH"
        visible=search_uids(client,"UNDELETED")
        removed_ids=reconcile_index(db,box,folder,validity,visible)
        update_inbox_counts(client,box,folder,visible)
        eligible=sorted(uid for uid in visible if before_uid is None or uid<before_uid)
        selected=eligible[-limit:]
        has_more=len(eligible)>len(selected)
        cursor=min(selected) if selected else None
        stage="FETCH"
        saved=fetch_indexed_headers(db,box,folder,validity,selected,client)
        if selected:
            folder.last_uid=max(folder.last_uid,max(selected))
        if set(selected)!=saved:
            raise MailError("IMAP změnil seznam zpráv během načítání. Obnov složku.")
        stage = "DATABASE"
        box.status, box.sync_error, box.last_sync = "ok", "", now()
        db.commit()
        return {"uids": selected, "has_more": has_more, "cursor": cursor,
                "uidvalidity": validity, "server_total": len(visible),
                "server_unread": box.server_unread_count if folder.name=="INBOX" else None,
                "removed_ids":removed_ids}
    except Exception as ex:
        db.rollback()
        message = (str(ex) if isinstance(ex, MailError) else
                   f"Načtení IMAP selhalo ve fázi {stage} ({type(ex).__name__}). "
                   "Ověřte stav serveru a čerstvý diagnostický log.")
        box.status, box.sync_error = "error", message[:380]
        db.commit()
        raise MailError(message) from None
    finally:
        try:
            client.logout()
        except Exception:
            pass



def set_server_flags(db, box, key, messages, action):
    """Propagate Seen/Flagged to IMAP; do not pretend local state is authoritative.

    One source folder per batch. Never auto-retry after an uncertain STORE.
    The row flags are updated only after server confirms UID+FLAGS.
    """
    if action not in ("read", "unread", "star", "unstar"):
        raise MailError("Neplatná akce se zprávou")
    if not messages or len(messages) > 50:
        raise MailError("V jedné dávce lze změnit 1 až 50 zpráv")
    folder_ids = {msg.folder_id for msg in messages}
    if len(folder_ids) != 1 or any(msg.mailbox_id != box.id or msg.moved for msg in messages):
        raise MailError("Zprávy musí být v jedné schránce a složce")
    folder = db.get(MailFolder, messages[0].folder_id)
    if not folder or folder.mailbox_id != box.id or any(
            msg.uidvalidity != folder.uidvalidity for msg in messages):
        raise MailError("UIDVALIDITY zpráv není aktuální")
    flag = r"\Seen" if action in ("read", "unread") else r"\Flagged"
    operation = "+FLAGS.SILENT" if action in ("read", "star") else "-FLAGS.SILENT"
    uids = sorted({msg.uid for msg in messages})
    uid_set = ",".join(str(uid) for uid in uids)
    client = _connect(box, key)
    try:
        typ, _ = client.select(quote_mailbox_name(folder.name), readonly=False)
        if typ != "OK":
            raise MailError("IMAP neumožňuje změnu příznaků v této složce")
        validity = client.response("UIDVALIDITY")[1]
        if not validity or int(validity[0]) != folder.uidvalidity:
            raise MailError("UIDVALIDITY se změnilo. Nejdříve obnovte schránku")
        typ, data = client.uid("FETCH", uid_set, "(UID FLAGS)")
        if typ != "OK":
            raise MailError("IMAP odmítl ověření UID")
        headers = [item[0] if isinstance(item, tuple) else item
                   for item in (data or [])]
        present = {int(m.group(1)) for head in headers if isinstance(head, bytes)
                   for m in [re.search(rb"\bUID\s+(\d+)\b", head, re.I)] if m}
        if present != set(uids):
            raise MailError("Zprávy již na serveru nejsou dostupné. Obnovte složku")
        typ, _ = client.uid("STORE", uid_set, operation, f"({flag})")
        if typ != "OK":
            raise MailError("IMAP nepotvrdil změnu příznaku. Před opakováním ověřte webmail")
        typ, data = client.uid("FETCH", uid_set, "(UID FLAGS)")
        if typ != "OK":
            raise MailError("Příznak byl odeslán, ale ověření selhalo; obnovte složku")
        remote = {}
        for item in (data or []):
            head = item[0] if isinstance(item, tuple) else item
            if not isinstance(head, bytes):
                continue
            uid = re.search(rb"\bUID\s+(\d+)\b", head, re.I)
            flags = re.search(rb"\bFLAGS\s+\(([^)]*)\)", head, re.I)
            if uid and flags:
                remote[int(uid.group(1))] = flags.group(1).decode("ascii", "replace")
        expected = action in ("read", "star")
        if set(remote) != set(uids) or any(
                (flag.lower() in remote[uid].lower().split()) != expected for uid in uids):
            raise MailError("IMAP nepotvrdil konečný stav příznaků. Obnovte složku")
        for msg in messages:
            msg.flags = remote[msg.uid]
        if folder.name=="INBOX" and action in ("read","unread"):
            box.server_counts_at=None
            try:
                visible=search_uids(client,"UNDELETED")
                update_inbox_counts(client,box,folder,visible)
            except Exception:
                pass
        db.commit()
        return len(uids)
    except MailError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise MailError("Změna IMAP příznaků je nejistá. Zkontrolujte stav na serveru") from None
    finally:
        try:
            client.logout()
        except Exception:
            pass


def _move_destination(db, box, action, target_folder_id=None):
    if action == "move":
        folder = db.get(MailFolder, target_folder_id) if isinstance(target_folder_id, int) else None
        if not folder or folder.mailbox_id != box.id:
            raise MailError("Vybraná cílová složka nepatří ke schránce")
        if r"\noselect" in (folder.special_use or "").lower():
            raise MailError("Do této IMAP složky nelze zprávy přesunout")
        return folder
    if action not in ("trash", "archive"):
        raise MailError("Neplatný cíl přesunu")
    return special_folder(db, box, action)



def is_trash_folder(folder):
    """Identify a real user-visible Trash leaf, regardless of stale LIST flags.

    This is deliberately narrower than substring matching ('Trash drafts'
    cannot be a Trash); full operations still revalidate mailbox and folder.
    """
    if folder is None:
        return False
    flags = (folder.special_use or "").lower().split()
    if r"\trash" in flags:
        return True
    name = decode_modified_utf7(folder.name).casefold()
    delimiter = folder.delimiter or "/"
    leaf = name.rsplit(delimiter, 1)[-1]
    if delimiter != "." and "." in leaf:
        leaf = leaf.rsplit(".", 1)[-1]
    return leaf in {"trash", "deleted messages", "deleted items",
                    "deleted", "koš", "kos", "bin"}


def special_folder(db, box, action):
    """Resolve a real IMAP destination; favor SPECIAL-USE, then known folder leaves.

    Names may be hierarchical (INBOX.Trash, INBOX/Sent), and the delimiter
    must come from LIST rather than assuming a slash.
    """
    folders = available_folders(db, box)
    flags = {"trash": r"\Trash", "archive": r"\Archive", "sent": r"\Sent"}
    flag = flags.get(action, "").lower()
    if flag:
        by_flag = [f for f in folders if flag in (f.special_use or "").lower().split()]
        if by_flag:
            return by_flag[0]
    if action == "archive":
        by_all = [f for f in folders if r"\all" in (f.special_use or "").lower().split()]
        if by_all:
            return by_all[0]
    names = {
        "trash": {"trash", "deleted messages", "deleted items", "deleted", "koš", "kos", "bin"},
        "archive": {"archive", "archiv"},
        "sent": {"sent", "sent items", "sent mail", "odeslané", "odeslane", "odeslaná pošta"},
    }.get(action, set())
    for f in folders:
        decoded = decode_modified_utf7(f.name).casefold()
        delimiter = f.delimiter or "/"
        if decoded.rsplit(delimiter, 1)[-1] in names:
            return f
    return None


def _uid_move_or_soft_delete(client, uids, target, *, known_deleted_uids=()):
    """MOVE; otherwise COPY+Deleted and *verified* source cleanup when safe.

    UIDPLUS: expunge only copied UIDs. On legacy IMAP standard EXPUNGE is used
    only when every Deleted UID is either this batch or an earlier EMA move
    recorded in the same source/UIDVALIDITY; never expunge unrelated UIDs.
    An unavoidable concurrent-client race remains on legacy servers, so do
    not attempt cleanup when preconditions or server status are uncertain.
    """
    capabilities = {word.upper() for item in getattr(client, "capabilities", [])
                    for word in (item if isinstance(item, bytes) else str(item).encode()).split()}
    if b"MOVE" in capabilities:
        result, _ = client.uid("MOVE", uids, quote_mailbox_name(target.name))
        if result != "OK":
            raise MailError("IMAP server odmítl UID MOVE; stav ověřte na serveru")
        return "move"
    result, _ = client.uid("COPY", uids, quote_mailbox_name(target.name))
    if result != "OK":
        raise MailError("IMAP odmítl kopírování do cílové složky; zdroj zůstal beze změn")
    try:
        result, _ = client.uid("STORE", uids, "+FLAGS.SILENT", r"(\Deleted)")
    except Exception:
        raise MailError("Kopie může být v cílové složce, ale označení zdroje selhalo. "
                        "Ověřte obě složky, operaci automaticky neopakujte") from None
    if result != "OK":
        raise MailError("Kopie může být v cílové složce, zdroj ale nebyl označen jako přesunutý. "
                        "Před opakováním ověřte obě složky")
    # COPY succeeded, so no retries even when EXPUNGE response is uncertain.
    selected = {int(uid) for uid in uids.split(",") if uid.isdigit()}
    if b"UIDPLUS" in capabilities:
        try:
            result, _ = client.uid("EXPUNGE", uids)
            return "copy-expunged" if result == "OK" else "copy-pending-cleanup"
        except Exception:
            return "copy-pending-cleanup"
    try:
        typ, response = client.uid("SEARCH", None, "DELETED")
        if typ != "OK" or not response:
            return "copy-pending-cleanup"
        actually_deleted = {int(uid) for uid in (response[0] or b"").split() if uid.isdigit()}
        permitted = selected | set(known_deleted_uids)
        if not selected.issubset(actually_deleted) or not actually_deleted.issubset(permitted):
            return "copy-pending-cleanup"
        # Last safe observable check. Standard EXPUNGE is not UID-targeted.
        # We cannot guarantee cross-client atomicity on older IMAP servers.
        result, _ = client.expunge()
        return "copy-expunged" if result == "OK" else "copy-pending-cleanup"
    except Exception:
        return "copy-pending-cleanup"


def _previously_moved_uids(db, box, source):
    """Only messages EMA itself marked moved within this source UIDVALIDITY."""
    return set(db.scalars(select(MailMessage.uid).where(
        MailMessage.mailbox_id == box.id, MailMessage.folder_id == source.id,
        MailMessage.uidvalidity == source.uidvalidity, MailMessage.moved.is_(True)
    ).limit(5000)).all())


def move_message(db, box, key, msg, action, *, target_folder_id=None):
    """Explicit server-side MOVE only. Trash never implies EXPUNGE or permanent deletion."""
    if msg.mailbox_id != box.id or msg.moved:
        raise MailError("Tato zpráva již byla přesunuta nebo není ve schránce")
    src = db.get(MailFolder, msg.folder_id)
    if src is None or src.mailbox_id != box.id or src.uidvalidity != msg.uidvalidity:
        raise MailError("Složka nebo UID zprávy se změnily. Nejdříve obnovte přehled")
    target = _move_destination(db, box, action, target_folder_id)
    client = _connect(box, key)
    try:
        # Folder LIST may not have run yet (especially on imported mailboxes).
        if target is None:
            _discover_on_client(db, box, client)
            target = _move_destination(db, box, action, target_folder_id)
        if target is None:
            raise MailError("Cílová složka Koš/Archiv nebyla na IMAP serveru nalezena; zkontrolujte názvy složek.")
        if target.id == src.id:
            raise MailError("Zpráva je již v cílové složce")
        validity, _ = _select(client, src)
        if validity != msg.uidvalidity:
            raise MailError("UIDVALIDITY se změnilo. Zprávu je nutné znovu načíst")
        # SELECT was readonly: reopen with write permissions before MOVE.
        typ, _ = client.select(quote_mailbox_name(src.name), readonly=False)
        if typ != "OK":
            raise MailError("Server neumožňuje zápis do zdrojové složky")
        current=client.response("UIDVALIDITY")[1]
        if not current or int(current[0])!=msg.uidvalidity:
            raise MailError("UIDVALIDITY se změnilo. Obnov složku.")
        if msg.uid not in search_uids(client,"UNDELETED"):
            raise MailError("Zpráva už není ve zdrojové složce. Obnov přehled.")
        db.info["ema_move_mode"] = _uid_move_or_soft_delete(
            client, str(msg.uid), target,
            known_deleted_uids=_previously_moved_uids(db, box, src))
        # Legacy cleanup can only EXPUNGE after checking Deleted UIDs. Keep
        # original row for
        # future UID reconciliation and its linked project, client and user flag.
        msg.moved = True
        if src.name=="INBOX" or target.name=="INBOX":
            box.server_counts_at=None
        if src.name=="INBOX":
            try:
                visible=search_uids(client,"UNDELETED")
                update_inbox_counts(client,box,src,visible)
            except Exception:
                pass
        db.commit()
        return target
    except Exception as ex:
        db.rollback()
        raise MailError(str(ex) if isinstance(ex, MailError)
                        else "Přesun IMAP zprávy není potvrzen; ověřte ji na serveru") from None
    finally:
        try:
            client.logout()
        except Exception:
            pass



def append_sent_copy(db, box, key, raw_message):
    """After confirmed SMTP send, store a copy in the *actual* remote Sent folder.

    This must never trigger a second SMTP attempt. A failed APPEND means sent
    without a confirmed copy, not failed mail delivery.
    """
    if not raw_message or len(raw_message) > 25_000_000:
        raise MailError("Odeslaná zpráva nemá platný formát pro uložení kopie")
    client = _connect(box, key)
    try:
        _discover_on_client(db, box, client)
        destination = special_folder(db, box, "sent")
        if destination is None:
            raise MailError("Na IMAP serveru není rozpoznána složka Odeslané")
        if google_mail.is_gmail(box):
            # Gmail SMTP saves its own Sent copy; never APPEND a duplicate.
            mid = str(BytesHeaderParser(policy=default).parsebytes(raw_message).get("Message-ID", ""))
            if not mid or not re.fullmatch(r"<[^<>\x00-\x20\"\\]+>", mid) or len(mid)>250:
                raise MailError("Gmail: nelze ověřit identifikátor kopie v Odeslaných")
            _select(client, destination)
            status, found = client.uid("SEARCH", None, "HEADER", "Message-ID", '"' + mid + '"')
            if status != "OK" or not found or not (found[0] or b"").strip():
                raise MailError("Gmail ukládá kopii automaticky; zatím není ověřena. Obnov Odeslané.")
        else:
            status, _ = client.append(quote_mailbox_name(destination.name), r"(\Seen)", None, raw_message)
            if status != "OK":
                raise MailError("IMAP server odmítl uložit kopii do složky Odeslané")
        db.commit()
        return destination
    except Exception as ex:
        db.rollback()
        raise MailError(str(ex) if isinstance(ex, MailError)
                        else "Kopii odeslaného e-mailu se nepodařilo uložit do IMAP") from None
    finally:
        try:
            client.logout()
        except Exception:
            pass



def move_many_messages(db, box, key, messages, action, *, target_folder_id=None):
    """One remote UID MOVE per mailbox/source-folder batch (up to 50 UIDs)."""
    if not messages or len(messages) > 50:
        raise MailError("Dávka přesunu musí obsahovat 1–50 zpráv")
    folders = {m.folder_id for m in messages}
    if len(folders) != 1 or any(m.mailbox_id != box.id or m.moved for m in messages):
        raise MailError("Přesun vyžaduje jednu zdrojovou složku a platné zprávy")
    src = db.get(MailFolder, messages[0].folder_id)
    if src is None or src.mailbox_id != box.id or any(m.uidvalidity != src.uidvalidity for m in messages):
        raise MailError("UIDVALIDITY se změnilo; nejprve obnov zprávy")
    target = _move_destination(db, box, action, target_folder_id)
    client = _connect(box, key)
    try:
        if target is None:
            _discover_on_client(db, box, client)
            target = _move_destination(db, box, action, target_folder_id)
        if target is None:
            raise MailError("Cílová složka Koš/Archiv nebyla na IMAP serveru nalezena")
        if target.id == src.id:
            raise MailError("Zprávy jsou již v cílové složce")
        validity, _ = _select(client, src)
        if validity != src.uidvalidity:
            raise MailError("UIDVALIDITY se změnilo; obnov zprávy a operaci ověř")
        status, _ = client.select(quote_mailbox_name(src.name), readonly=False)
        if status != "OK":
            raise MailError("IMAP server neumožňuje zápis do zdrojové složky")
        current=client.response("UIDVALIDITY")[1]
        if not current or int(current[0])!=src.uidvalidity:
            raise MailError("UIDVALIDITY se změnilo. Obnov složku.")
        requested={m.uid for m in messages}
        if not requested.issubset(search_uids(client,"UNDELETED")):
            raise MailError("Některé zprávy už nejsou ve zdrojové složce. Obnov přehled.")
        uids = ",".join(str(uid) for uid in sorted(requested))
        db.info["ema_move_mode"] = _uid_move_or_soft_delete(
            client, uids, target,
            known_deleted_uids=_previously_moved_uids(db, box, src))
        for m in messages:
            m.moved = True
        if src.name=="INBOX" or target.name=="INBOX":
            box.server_counts_at=None
        if src.name=="INBOX":
            try:
                visible=search_uids(client,"UNDELETED")
                update_inbox_counts(client,box,src,visible)
            except Exception:
                pass
        db.commit()
        return target
    except Exception as ex:
        db.rollback()
        raise MailError(str(ex) if isinstance(ex, MailError)
                        else "Hromadný přesun není potvrzen. Před opakováním ověřte IMAP") from None
    finally:
        try:
            client.logout()
        except Exception:
            pass


def empty_trash_batch(db, box, key, folder, *, limit=100):
    """Delete at most 100 messages from the verified Trash folder only.

    UIDPLUS uses targeted UID EXPUNGE. Legacy IMAP may use regular EXPUNGE
    *only* when the complete Trash fits the limit, because standard EXPUNGE
    removes every message marked Deleted in the selected folder.
    Never use regular EXPUNGE in INBOX or for a partial Trash page.
    """
    if folder.mailbox_id != box.id:
        raise MailError("Koš nepatří k vybrané schránce")
    if special_folder(db, box, "trash") is None or special_folder(db, box, "trash").id != folder.id:
        raise MailError("Vybraná složka není ověřený serverový Koš")
    limit = max(1, min(int(limit), 100))
    client = _connect(box, key)
    try:
        capabilities = {word.upper() for item in getattr(client, "capabilities", [])
                        for word in (item if isinstance(item, bytes) else str(item).encode()).split()}
        uidplus = b"UIDPLUS" in capabilities
        status, _ = client.select(quote_mailbox_name(folder.name), readonly=False)
        if status != "OK":
            raise MailError("IMAP server neumožnil otevření Koše pro mazání")
        valid_info = client.response("UIDVALIDITY")[1]
        validity = int(valid_info[0]) if valid_info and valid_info[0] else 0
        if not validity or (folder.uidvalidity and folder.uidvalidity != validity):
            raise MailError("Koš změnil UIDVALIDITY. Nejdříve obnov složku")
        status, data = client.uid("SEARCH", None, "ALL")
        if status != "OK":
            raise MailError("Nelze ověřit obsah IMAP Koše")
        all_uids = sorted(int(x) for x in (data[0] or b"").split() if x.isdigit())
        if not uidplus and len(all_uids) > limit:
            raise MailError(f"Koš obsahuje {len(all_uids)} zpráv. Server bez UIDPLUS "
                            f"neumí bezpečně smazat jen {limit} zpráv; nic nebylo smazáno.")
        selected = all_uids[:limit]
        for start in range(0, len(selected), 50):
            batch = ",".join(str(x) for x in selected[start:start+50])
            status, _ = client.uid("STORE", batch, "+FLAGS.SILENT", r"(\Deleted)")
            if status != "OK":
                raise MailError("IMAP server odmítl označení zpráv ke smazání")
            if uidplus:
                status, _ = client.uid("EXPUNGE", batch)
                if status != "OK":
                    raise MailError("IMAP server nepotvrdil cílené smazání; neopakujte bez kontroly")
                for row in db.scalars(select(MailMessage).where(
                        MailMessage.folder_id == folder.id, MailMessage.uidvalidity == validity,
                        MailMessage.uid.in_(selected[start:start+50]))).all():
                    row.moved = True
                db.commit()
        if not uidplus and selected:
            # All server Trash UIDs were explicitly selected and flagged above;
            # standard EXPUNGE is permitted only on this entire Trash folder.
            status, _ = client.expunge()
            if status != "OK":
                raise MailError("IMAP server nepotvrdil vysypání Koše. Zkontrolujte obsah před opakováním")
            for row in db.scalars(select(MailMessage).where(
                    MailMessage.folder_id == folder.id, MailMessage.uidvalidity == validity,
                    MailMessage.uid.in_(selected))).all():
                row.moved = True
            db.commit()
        return len(selected), len(all_uids) > len(selected)
    except Exception as ex:
        db.rollback()
        raise MailError(str(ex) if isinstance(ex, MailError)
                        else "Mazání Koše není potvrzené; ověřte jeho obsah na IMAP serveru") from None
    finally:
        try:
            client.logout()
        except Exception:
            pass



def _trash_selected_state(client, folder, *, readonly):
    """Verify the real server Trash and capture a precise immutable UID boundary."""
    # Reconfirm the exact selected folder with fresh server LIST before ANY
    # destructive command. Neither local flags nor the mailbox's INBOX is enough.
    status, listed = client.list()
    if status != "OK":
        raise MailError("Před vysypáním Koše nelze ověřit seznam serverových složek")
    remote = [parsed for line in (listed or [])
              if (parsed := parse_list_line(line)) and parsed[0] == folder.name]
    if len(remote) != 1:
        raise MailError("Vybraná složka Koš neodpovídá přesně seznamu složek IMAP serveru")
    live_flags = remote[0][1].lower().split()
    if any(flag in live_flags for flag in (r"\inbox",r"\all",r"\sent",r"\drafts")) or (
            r"\trash" not in live_flags and not is_trash_folder(folder)):
        raise MailError("Server nepotvrdil vybranou složku jako samostatný Koš")
    typ, exists = client.select(quote_mailbox_name(folder.name), readonly=readonly)
    if typ != "OK":
        raise MailError("IMAP server neotevřel složku Koš")
    valid = client.response("UIDVALIDITY")[1]
    try:
        uidvalidity = int(valid[0]) if valid and valid[0] else 0
    except (ValueError, TypeError):
        uidvalidity = 0
    if not uidvalidity or (folder.uidvalidity and uidvalidity != folder.uidvalidity):
        raise MailError("UIDVALIDITY Koše se změnilo. Obnovte složku před mazáním.")
    def search_uids(*conditions):
        typ, result = client.uid("SEARCH", None, *conditions)
        if typ != "OK" or not result:
            raise MailError("IMAP server nepotvrdil počty zpráv v Koši")
        return {int(uid) for uid in (result[0] or b"").split() if uid.isdigit()}

    # Roundcube's blue folder badge can show UNREAD, while SELECT/SEARCH ALL
    # counts physical messages including already \\Deleted copies.
    uids = search_uids("ALL")
    visible = search_uids("UNDELETED")
    unread = search_uids("UNDELETED", "UNSEEN")
    if not visible.issubset(uids) or not unread.issubset(visible):
        raise MailError("IMAP server vrátil nekonzistentní počet zpráv. Načtěte Koš znovu.")
    try:
        exists_count = int(exists[0])
    except (ValueError, TypeError, IndexError):
        raise MailError("Nelze ověřit počet zpráv v Koši") from None
    if exists_count != len(uids):
        raise MailError("Obsah Koše se během kontroly změnil. Načtěte počet znovu.")
    return {"count": len(uids), "uidvalidity": uidvalidity,
            # Hash the exact UID membership; count + max UID alone is insufficient.
            "uid_digest": hashlib.sha256(
                ",".join(str(uid) for uid in sorted(uids)).encode("ascii")
            ).hexdigest(),
            "max_uid": max(uids, default=0),
            "visible_count": len(visible),
            "unread_count": len(unread),
            "already_deleted": len(uids) - len(visible)}


def _verify_trash_scope(db, box, folder):
    if folder.mailbox_id != box.id:
        raise MailError("Koš nepatří vybrané schránce")
    if (folder.name or "").upper() == "INBOX" or (folder.name or "").strip() in ("", "/"):
        raise MailError("Příchozí poštu ani celou schránku nelze vysypat")
    if any(flag in (folder.special_use or "").lower().split()
           for flag in (r"\all", r"\inbox", r"\sent", r"\drafts")):
        raise MailError("Vybraná složka není bezpečně odděleným Košem")
    if not is_trash_folder(folder):
        raise MailError("Tato složka není ověřeným IMAP Košem dané schránky")
    # Explicitly selected Trash is allowed even when a stale SPECIAL-USE LIST
    # cache points at another folder. The real server must still SELECT it.


def preview_trash_all(db, box, key, folder):
    """Read-only snapshot for a separate, explicit all-trash confirmation page."""
    _verify_trash_scope(db, box, folder)
    client = _connect(box, key)
    try:
        return _trash_selected_state(client, folder, readonly=True)
    except Exception as ex:
        raise MailError(str(ex) if isinstance(ex, MailError) else
                        "Nepodařilo se ověřit obsah serverového Koše.") from None
    finally:
        try:
            client.logout()
        except Exception:
            pass


def empty_trash_all(db, box, key, folder, expected):
    """Delete a confirmed *entire* Trash even on legacy IMAP without UIDPLUS.

    Standard EXPUNGE is safe only in a verified Trash, not for arbitrary
    folders or subsets. One UID STORE range, one server-side EXPUNGE.
    The preview snapshot count/uidvalidity/highest UID must still match.
    """
    _verify_trash_scope(db, box, folder)
    if (not isinstance(expected, dict) or
            any(not isinstance(expected.get(k), int) or isinstance(expected.get(k), bool)
                for k in ("count", "uidvalidity", "max_uid")) or
            expected["count"] < 0 or expected["max_uid"] < 0 or
            not isinstance(expected.get("uid_digest"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", expected["uid_digest"])):
        raise MailError("Neplatné potvrzení vyprázdnění Koše")
    client = _connect(box, key)
    try:
        observed = _trash_selected_state(client, folder, readonly=False)
        # Read/unread flags may change normally. Verify identity and visible
        # membership instead, so even a new \\Deleted state invalidates preview.
        identity = ("count", "uidvalidity", "max_uid", "uid_digest",
                    "visible_count", "already_deleted")
        if any(observed.get(key) != expected.get(key) for key in identity):
            raise MailError("Počet nebo UID zpráv v Koši se změnily od potvrzení. "
                            "Nic nebylo smazáno, načtěte potvrzení znovu.")
        if not observed["count"]:
            return 0
        # Never use UID 1:*: that could mark messages delivered during this request.
        # Only existing UIDs <= the last UID the user explicitly confirmed.
        sequence = f"1:{observed['max_uid']}"
        typ, _ = client.uid("STORE", sequence, "+FLAGS.SILENT", r"(\Deleted)")
        if typ != "OK":
            raise MailError("IMAP server odmítl označení Koše k výmazu. "
                            "Stav je nejistý; zkontrolujte Koš před opakováním.")
        capabilities = {word.upper() for item in getattr(client, "capabilities", [])
                        for word in (item if isinstance(item, bytes) else str(item).encode()).split()}
        if b"UIDPLUS" in capabilities:
            typ, _ = client.uid("EXPUNGE", sequence)
        else:
            # The user explicitly chose EMPTY ENTIRE TRASH (not a subset).
            # This is the sole place regular EXPUNGE is allowed.
            typ, _ = client.expunge()
        if typ != "OK":
            raise MailError("IMAP server nepotvrdil vyprázdnění Koše. "
                            "Zkontrolujte skutečný stav na serveru; automaticky neopakujte.")
        # One SQL statement, independent of how many remote messages existed.
        db.execute(update(MailMessage).where(
            MailMessage.mailbox_id == box.id,
            MailMessage.folder_id == folder.id,
            MailMessage.uidvalidity == observed["uidvalidity"],
            MailMessage.uid <= observed["max_uid"]
        ).values(moved=True))
        db.commit()
        return observed["count"]
    except Exception as ex:
        db.rollback()
        raise MailError(str(ex) if isinstance(ex, MailError)
                        else "Vyprázdnění Koše není potvrzené; ověřte stav na IMAP serveru") from None
    finally:
        try:
            client.logout()
        except Exception:
            pass
