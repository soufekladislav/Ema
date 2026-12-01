"""Read-only, bounded IMAP history -> canonical CRM contacts (Issue #98)."""
from datetime import datetime, timezone, timedelta
from email.parser import BytesHeaderParser
from email.policy import default
from email.utils import getaddresses, parsedate_to_datetime
import re
from sqlalchemy import select
from .mail_service import MailError, _connect, quote_mailbox_name
from .mail_folders import _discover_on_client, decode_modified_utf7, parse_list_line
from .models import Contact, ContactOrigin, Mailbox, MailFolder, MailHarvestCursor, MailHarvestReview, now

HEADER_REQUEST = "(UID BODY.PEEK[HEADER.FIELDS (FROM TO CC REPLY-TO DATE LIST-ID LIST-UNSUBSCRIBE PRECEDENCE AUTO-SUBMITTED X-SPAM-FLAG X-SPAM-STATUS)])"
EMAIL_PATTERN = re.compile(r"^[A-Z0-9.!#$%&'*+/=?^_{}|~-]+@[A-Z0-9](?:[A-Z0-9-]*[A-Z0-9])?(?:\.[A-Z0-9](?:[A-Z0-9-]*[A-Z0-9])?)+$", re.I)
AUTOMATIC_LOCAL = re.compile(r"^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|postmaster|bounce(?:s)?|unsubscribe|newsletter|notification(?:s)?|auto[-_.]?reply|robot|daemon)$", re.I)
SKIP_FLAGS = ("\\junk", "\\trash", "\\drafts")
SKIP_NAMES = {"spam", "junk", "trash", "deleted", "deleted items", "bin", "kos", "koš", "draft", "drafts", "koncepty", "nevyzadana posta", "nevyžádaná pošta", "bulk mail"}


def skip_folder(folder):
    flags = (folder.special_use or "").casefold()
    if any(flag in flags for flag in SKIP_FLAGS):
        return True
    name = decode_modified_utf7(folder.name).replace(folder.delimiter or "/", "/")
    return any(s.strip().casefold() in SKIP_NAMES for s in name.split("/"))


def clean_address(value):
    email = str(value or "").strip().lower()
    return email if len(email) <= 190 and EMAIL_PATTERN.fullmatch(email) else ""


def clean_name(value, address):
    name = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip(" <> \t")
    if len(name) < 2 or "@" in name or name.casefold() in {"unknown", "undisclosed-recipients"}:
        name = address.split("@", 1)[0].replace(".", " ").replace("_", " ")
    return (re.sub(r"\s+", " ", name).strip() or address)[:190]


def _header_from_imap(data):
    raw = next((p[1] for p in (data or []) if isinstance(p, tuple) and len(p) > 1 and isinstance(p[1], bytes)), None)
    if raw is None or len(raw) > 96 * 1024:
        raise MailError("IMAP server nevrátil platnou omezenou hlavičku")
    return BytesHeaderParser(policy=default).parsebytes(raw)


def _seen_date(headers):
    try:
        dt = parsedate_to_datetime(str(headers.get("Date", "")))
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        if datetime(1990, 1, 1) <= dt <= now() + timedelta(days=1):
            return dt
    except (ValueError, TypeError, OverflowError):
        pass
    return now()


def _message_category(headers):
    if str(headers.get("X-Spam-Flag", "")).casefold() == "yes" or str(headers.get("X-Spam-Status", "")).casefold().startswith("yes"):
        return "spam"
    if headers.get("List-Id") or headers.get("List-Unsubscribe"):
        return "newsletter"
    if str(headers.get("Precedence", "")).strip().casefold() in {"bulk", "list", "junk"}:
        return "newsletter"
    auto = str(headers.get("Auto-Submitted", "")).strip().casefold()
    return "automated" if auto and auto != "no" else ""


def extract_address_candidates(headers, own_addresses):
    """From/To/Cc/Reply-To; no Bcc assumptions and no MIME-body processing."""
    category = _message_category(headers)
    candidates = {}
    for key in ("From", "To", "Cc", "Reply-To"):
        for display, raw_address in getaddresses([str(x) for x in headers.get_all(key, [])]):
            address = clean_address(raw_address)
            if not address or address in own_addresses:
                continue
            reason = category or ("automated" if AUTOMATIC_LOCAL.fullmatch(address.split("@", 1)[0]) else "")
            if address not in candidates or (candidates[address][2] and not reason):
                candidates[address] = (address, clean_name(display, address), reason)
    return list(candidates.values())


def record_review(db, box, address, name, reason, seen_at):
    item = db.scalar(select(MailHarvestReview).where(MailHarvestReview.mailbox_id == box.id, MailHarvestReview.email == address))
    if item is None:
        db.add(MailHarvestReview(organization_id=box.organization_id, mailbox_id=box.id, email=address,
                                 name=name, reason=reason, first_seen_at=seen_at, last_seen_at=seen_at))
        return True
    item.occurrences += 1
    item.first_seen_at, item.last_seen_at = min(item.first_seen_at, seen_at), max(item.last_seen_at, seen_at)
    return False


def record_contact(db, box, address, name, seen_at, cache):
    contacts = cache.get(box.organization_id)
    if contacts is None:
        existing = db.scalars(select(Contact).where(Contact.organization_id == box.organization_id).order_by(Contact.id)).all()
        contacts = {}
        for item in existing:
            key = clean_address(item.email)
            if key:
                contacts.setdefault(key, item)
        cache[box.organization_id] = contacts
    item = contacts.get(address)
    created = False
    if item is None:
        item = Contact(organization_id=box.organization_id, email=address, name=name, phone="")
        db.add(item)
        db.flush()
        contacts[address] = item
        created = True
    source = "IMAP mailbox #" + str(box.id)
    origin = db.scalar(select(ContactOrigin).where(
        ContactOrigin.organization_id == box.organization_id,
        ContactOrigin.source_kind == "mail_correspondent",
        ContactOrigin.source_site == source, ContactOrigin.external_id == address))
    if origin is None:
        db.add(ContactOrigin(organization_id=box.organization_id, contact_id=item.id,
                             source_kind="mail_correspondent", source_site=source,
                             external_id=address, first_seen_at=seen_at, last_seen_at=seen_at))
    else:
        origin.first_seen_at = min(origin.first_seen_at, seen_at)
        origin.last_seen_at = max(origin.last_seen_at, seen_at)
    return created


def scan_folder_batch(db, box, client, folder, own_addresses, cache, *, batch_size=50):
    """Atomic DB checkpoint after a bounded header-only IMAP batch."""
    typ, _ = client.select(quote_mailbox_name(folder.name), readonly=True)
    if typ != "OK":
        raise MailError("IMAP složka není dostupná")
    response = client.response("UIDVALIDITY")[1]
    validity = int(response[0]) if response and response[0] else 0
    if validity <= 0:
        raise MailError("Server neposkytl UIDVALIDITY")
    cursor = db.scalar(select(MailHarvestCursor).where(
        MailHarvestCursor.mailbox_id == box.id, MailHarvestCursor.folder_name == folder.name))
    if cursor is None:
        cursor = MailHarvestCursor(organization_id=box.organization_id, mailbox_id=box.id,
                                   folder_name=folder.name, uidvalidity=validity)
        db.add(cursor)
        db.flush()
    if cursor.uidvalidity != validity:
        cursor.uidvalidity, cursor.last_uid = validity, 0
        cursor.complete, cursor.scanned = False, 0
    if cursor.last_uid:
        # Keep incremental scans cheap even after a mailbox has 100k messages.
        typ, result = client.uid("SEARCH", None, "UID", str(cursor.last_uid + 1) + ":*")
    else:
        typ, result = client.uid("SEARCH", None, "ALL")
    if typ != "OK":
        raise MailError("IMAP UID SEARCH selhalo")
    ids = sorted({int(x) for x in (result[0] or b"").split() if x.isdigit() and int(x) > cursor.last_uid})
    chosen = ids[:batch_size]
    created = reviewed = 0
    for uid in chosen:
        typ, data = client.uid("FETCH", str(uid), HEADER_REQUEST)
        if typ != "OK":
            raise MailError("IMAP server odmítl načíst hlavičku")
        headers = _header_from_imap(data)
        seen_at = _seen_date(headers)
        for address, name, reason in extract_address_candidates(headers, own_addresses):
            if reason:
                reviewed += int(record_review(db, box, address, name, reason, seen_at))
            else:
                created += int(record_contact(db, box, address, name, seen_at, cache))
        cursor.last_uid = uid
        cursor.scanned += 1
    cursor.complete = len(ids) <= len(chosen)
    cursor.updated_at, cursor.last_error = now(), ""
    cursor.new_contacts += created
    cursor.reviewed += reviewed
    db.commit()
    return {"scanned": len(chosen), "contacts": created, "review": reviewed, "complete": cursor.complete}


def harvest_mailbox(db, box, key, *, budget=250, batch_size=50, cache=None):
    """All selectable non-junk folders, but one bounded batch per folder and run."""
    cache = cache if cache is not None else {}
    client = None
    stats = {"scanned": 0, "contacts": 0, "review": 0, "folders": 0, "skipped_folders": 0, "complete": True}
    try:
        client = _connect(box, key)
        _discover_on_client(db, box, client)
        db.commit()
        own_addresses = set()
        for candidate in db.scalars(select(Mailbox).where(Mailbox.organization_id == box.organization_id)):
            own_addresses.update((clean_address(candidate.address), clean_address(candidate.username),
                                  clean_address(candidate.smtp_username)))
        own_addresses.discard("")
        # Old folder rows remain in our index after IMAP DELETE. Never let a
        # stale local reference block the history scan of existing folders.
        status, listed = client.list()
        if status != "OK":
            raise MailError("IMAP server neposkytl aktuální složky")
        available = {parsed[0] for raw in (listed or [])[:300]
                     if (parsed := parse_list_line(raw)) is not None}
        folders = db.scalars(select(MailFolder).where(
            MailFolder.mailbox_id == box.id,
            MailFolder.name.in_(available)).order_by(MailFolder.name)).all() if available else []
        for folder in folders:
            if skip_folder(folder):
                stats["skipped_folders"] += 1
                continue
            if stats["scanned"] >= budget:
                stats["complete"] = False
                break
            result = scan_folder_batch(db, box, client, folder, own_addresses, cache,
                                       batch_size=min(batch_size, budget - stats["scanned"]))
            stats["folders"] += 1
            for field in ("scanned", "contacts", "review"):
                stats[field] += result[field]
            if not result["complete"]:
                stats["complete"] = False
        return stats
    except Exception:
        db.rollback()
        # Never put raw IMAP server exceptions or credentials into logs/CRM.
        raise MailError("Historické načítání selhalo; zkontrolujte IMAP přístup a pokračujte další dávkou") from None
    finally:
        if client is not None:
            try: client.logout()
            except Exception: pass
