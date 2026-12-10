"""Small IMAP/SMTP adapter. Never mirrors MIME bodies or attachments in the DB."""
import email
import imaplib
import ipaddress
import re
import smtplib
import socket
import ssl
from email.utils import getaddresses, make_msgid, formatdate
from pathlib import PurePath
from datetime import timezone
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesHeaderParser
from email.policy import default
from email.utils import parsedate_to_datetime
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from .models import MailFolder, MailMessage, now
from .mail_render import make_preview, MAX_PREVIEW_BYTES
from . import google_mail


class MailError(Exception):
    pass


def validate_mail_host(host):
    """Fail closed for localhost/private IP DNS; only externally routable endpoints."""
    host = (host or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{2,188}", host) or host.endswith("."):
        raise MailError("Neplatný název poštovního serveru")
    if host in ("localhost",) or host.endswith((".local", ".internal")):
        raise MailError("Lokální poštovní server není povolen")
    try:
        addresses = {ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, None)}
    except (socket.gaierror, ValueError, OSError) as ex:
        raise MailError("Poštovní server není dostupný v DNS") from ex
    if not addresses or any(not address.is_global for address in addresses):
        raise MailError("Pro připojení je nutná veřejná IP adresa")
    return host


def quote_mailbox_name(name):
    """imaplib does not quote folder arguments; preserve modified UTF-7 safely."""
    if not isinstance(name, str) or not name or len(name) > 190 or any(
        char in name for char in ("\r", "\n", "\x00")
    ):
        raise MailError("Neplatná IMAP složka")
    try:
        name.encode("ascii")
    except UnicodeEncodeError:
        raise MailError("IMAP složka není v serverovém kódování") from None
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def encrypt_password(password, key):
    if not key:
        raise MailError("Chybí MAIL_ENCRYPTION_KEY")
    return Fernet(key.encode("ascii")).encrypt(password.encode()).decode("ascii")


def decrypt_password(ciphertext, key):
    if not key:
        raise MailError("Chybí MAIL_ENCRYPTION_KEY")
    return Fernet(key.encode("ascii")).decrypt(ciphertext.encode()).decode()


def decrypt_mailbox_credential(box, key):
    """Decrypt either a legacy password or the explicitly tagged OAuth refresh token."""
    value = box.credential
    if google_mail.is_oauth(box):
        value = value[len(google_mail.PREFIX):]
    return decrypt_password(value, key)


def _mail_auth(box, key):
    secret = decrypt_mailbox_credential(box, key)
    if google_mail.is_oauth(box):
        try:
            google_mail.validate_target(box)
            return google_mail.access_token(secret)
        except google_mail.GoogleOAuthError as ex:
            raise MailError(str(ex)) from None
    return secret


def _smtp_auth(smtp, box, secret):
    username = getattr(box, "smtp_username", "") or box.username
    if google_mail.is_oauth(box):
        raw = google_mail.sasl(username, secret)
        smtp.auth("XOAUTH2", lambda challenge=None: raw if challenge is None else "")
    else:
        smtp.login(username, secret)


def _connect(box, key):
    """Connect safely and map connection/authentication failures to actionable user messages."""
    validate_mail_host(box.imap_host)
    try:
        password = _mail_auth(box, key)
    except (InvalidToken, ValueError, UnicodeError):
        raise MailError("Uložené heslo schránky nelze rozšifrovat. Ověřte původní MAIL_ENCRYPTION_KEY; klíč neměňte naslepo.") from None
    try:
        client = imaplib.IMAP4_SSL(box.imap_host, box.imap_port, ssl_context=ssl.create_default_context(), timeout=18)
    except ssl.SSLError:
        raise MailError("IMAP TLS certifikát nebo zabezpečené spojení není v pořádku.") from None
    except (OSError, TimeoutError):
        raise MailError("Nelze navázat spojení s IMAP serverem (port 993). Zkontrolujte hostitele a dostupnost z Exonu.") from None
    try:
        if google_mail.is_oauth(box):
            raw = google_mail.sasl(box.username, password).encode("utf-8")
            client.authenticate("XOAUTH2", lambda challenge: raw if not challenge else b"")
        else:
            client.login(box.username, password)
        return client
    except (imaplib.IMAP4.error, ssl.SSLError, OSError, TimeoutError) as ex:
        try:
            client.logout()
        except Exception:
            pass
        if isinstance(ex, imaplib.IMAP4.error):
            raise MailError("IMAP server odmítl přihlášení. Ověřte IMAP login, heslo a případné aplikační heslo.") from None
        if isinstance(ex, ssl.SSLError):
            raise MailError("Při IMAP přihlášení selhalo zabezpečené spojení TLS.") from None
        raise MailError("Spojení s IMAP serverem se během přihlášení přerušilo.") from None



def verify_imap_connection(box, key):
    """Explicit read-only IMAP login/SELECT check; no message reads or writes."""
    client = None
    try:
        client = _connect(box, key)
        typ, _ = client.select("INBOX", readonly=True)
        if typ != "OK":
            raise MailError("IMAP přihlášení funguje, ale složka INBOX není dostupná")
        return True, "IMAP TLS, přihlášení a INBOX ověřeny"
    except MailError as ex:
        return False, str(ex)[:240]
    except Exception:
        return False, "IMAP server nepotvrdil přihlášení a dostupnost INBOX"
    finally:
        if client is not None:
            try: client.logout()
            except Exception: pass


def verify_smtp_connection(box, key):
    """Test SMTP TLS authentication and NOOP, explicitly NEVER send mail."""
    try:
        validate_mail_host(box.smtp_host)
        if box.smtp_port not in (465, 587):
            raise MailError("SMTP podporuje pouze TLS na portu 465 nebo 587")
        password = _mail_auth(box, key)
        username = box.smtp_username or box.username
        if box.smtp_port == 465:
            with smtplib.SMTP_SSL(box.smtp_host, 465, timeout=15,
                                  context=ssl.create_default_context()) as smtp:
                _smtp_auth(smtp, box, password)
                code, _ = smtp.noop()
        else:
            with smtplib.SMTP(box.smtp_host, 587, timeout=15) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                _smtp_auth(smtp, box, password)
                code, _ = smtp.noop()
        if not (200 <= int(code) < 300):
            return False, "SMTP autentizace proběhla, ale server odmítl test spojení"
        return True, "SMTP TLS, přihlášení a NOOP ověřeny (bez odeslání)"
    except smtplib.SMTPAuthenticationError:
        return False, "SMTP odmítlo uživatelské jméno nebo heslo"
    except (InvalidToken, ValueError):
        return False, "Šifrované heslo není dostupné; ověřte MAIL_ENCRYPTION_KEY"
    except (smtplib.SMTPException, OSError, TimeoutError, ssl.SSLError, MailError) as ex:
        if isinstance(ex, MailError):
            return False, str(ex)[:240]
        return False, "SMTP server nebo jeho zabezpečené připojení není dostupné"
    except Exception:
        return False, "SMTP ověření selhalo; žádný e-mail nebyl odeslán"


def parse_metadata(raw, uid, box_id, folder_id, uidvalidity):
    """Only header bytes (not MIME bodies) are ever passed here."""
    pieces = [p for p in raw if isinstance(p, tuple) and len(p) > 1]
    if not pieces:
        raise MailError("IMAP nevrátil hlavičku zprávy")
    raw_info = pieces[0][0].decode("ascii", "replace")
    header = BytesHeaderParser(policy=default).parsebytes(pieces[0][1])
    size_match = re.search(r"RFC822.SIZE\s+(\d+)", raw_info, re.I)
    flag_match = re.search(r"FLAGS\s+\(([^)]*)\)", raw_info, re.I)
    try:
        dt = parsedate_to_datetime(str(header.get("Date", "")))
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, TypeError, OverflowError):
        dt = None
    return MailMessage(
        mailbox_id=box_id, folder_id=folder_id, uidvalidity=uidvalidity, uid=int(uid),
        subject=str(header.get("Subject", ""))[:500],
        sender=str(header.get("From", ""))[:500],
        recipients=str(header.get("To", ""))[:600],
        message_id=str(header.get("Message-ID", ""))[:240],
        sent_at=dt,
        size_bytes=int(size_match.group(1)) if size_match else 0,
        flags=flag_match.group(1)[:160] if flag_match else "",
    )


def sync_inbox(db, box, key, limit=30):
    """IMAP UID metadata sync. Safe to rerun; never downloads bodies or attachments."""
    limit = max(1, min(int(limit), 100))
    client = None
    count = 0
    try:
        client = _connect(box, key)
        typ, selected = client.select("INBOX", readonly=True)
        if typ != "OK":
            raise MailError("Nelze otevřít INBOX")
        if selected and selected[0] is not None:
            try:
                box.server_message_count = int(selected[0])
            except (ValueError, TypeError):
                box.server_message_count = None
        validity_raw = client.response("UIDVALIDITY")[1]
        uidvalidity = int(validity_raw[0]) if validity_raw and validity_raw[0] else 0
        if uidvalidity <= 0:
            raise MailError("Server neposkytl UIDVALIDITY; synchronizace je pozastavena")
        folder = db.scalar(select(MailFolder).where(MailFolder.mailbox_id == box.id, MailFolder.name == "INBOX"))
        if folder is None:
            folder = MailFolder(mailbox_id=box.id, name="INBOX", uidvalidity=uidvalidity)
            db.add(folder)
            db.flush()
        elif folder.uidvalidity != uidvalidity:
            folder.uidvalidity, folder.last_uid = uidvalidity, 0
        initial = folder.last_uid == 0
        if initial:
            typ, search = client.uid("SEARCH", None, "ALL")  # UID list only, no message data
        else:
            typ, search = client.uid("SEARCH", None, "UID", f"{folder.last_uid + 1}:*")
        if typ != "OK":
            raise MailError("Server odmítl UID SEARCH")
        found = sorted({int(x) for x in (search[0] or b"").split() if x.isdigit() and int(x) > folder.last_uid})
        ids = (found[-limit:] if initial else found[:limit])  # initial sync starts with newest messages
        for uid in ids:
            typ, item = client.uid("FETCH", str(uid), "(FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])")
            if typ != "OK":
                raise MailError("Chyba při čtení hlaviček")
            message = parse_metadata(item, uid, box.id, folder.id, uidvalidity)
            old = db.scalar(select(MailMessage.id).where(MailMessage.folder_id == folder.id, MailMessage.uidvalidity == uidvalidity, MailMessage.uid == uid))
            if not old:
                db.add(message)
                count += 1
            folder.last_uid = uid
        box.status, box.sync_error, box.last_sync = "ok", "", now()
        db.commit()
        return count
    except Exception as ex:
        db.rollback()
        # Never persist raw IMAP exceptions, tokens or server traceback into customer-facing UI.
        description = str(ex)[:380] if isinstance(ex, MailError) else "IMAP synchronizace selhala. Zkontrolujte server a zkuste znovu."
        box.status, box.sync_error = "error", description
        db.commit()
        raise MailError(description) from None
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass


MAX_MAIL_MIME_BYTES = 30 * 1024 * 1024
MIME_CHUNK_SIZE = 512 * 1024


def fetch_message_mime(box, row, key, *, folder_name="INBOX", max_bytes=MAX_MAIL_MIME_BYTES):
    """Fetch an explicit IMAP UID in bounded chunks, without saving MIME to SQL.

    All downloaded data exists only in request memory. IMAP UIDVALIDITY protects
    against using a recycled UID. A hard upper bound protects Passenger RAM.
    """
    if row.mailbox_id != box.id or row.moved:
        raise MailError("Zpráva již neexistuje v této schránce")
    if row.size_bytes and row.size_bytes > max_bytes:
        raise MailError("Zpráva je větší než bezpečný limit 30 MB. "
                        "Pro velmi velké přílohy použijte původní webmail.")
    client = _connect(box, key)
    try:
        typ, _ = client.select(quote_mailbox_name(folder_name), readonly=True)
        if typ != "OK":
            raise MailError("Nelze otevřít složku zprávy")
        current = client.response("UIDVALIDITY")[1]
        if not current or int(current[0]) != row.uidvalidity:
            raise MailError("UID zprávy se na serveru změnilo. Nejdříve obnovte složku.")
        # A small-message compatibility fallback for servers with broken partial FETCH.
        # Refresh the advertised size first; never request a full large message.
        def full_small_message():
            status, data = client.uid("FETCH", str(row.uid), "(UID RFC822.SIZE)")
            if status != "OK":
                raise MailError("IMAP server nepotvrdil velikost zprávy")
            headers = b" ".join(v for v in (data or []) if isinstance(v, bytes))
            size = re.search(rb"\\bRFC822.SIZE (\\d+)\\b", headers, re.I)
            uid = re.search(rb"\\bUID (\\d+)\\b", headers, re.I)
            if not size or not uid or int(uid.group(1)) != row.uid:
                raise MailError("IMAP server nepotvrdil identitu zprávy")
            n=int(size.group(1))
            if not 0<n<=min(max_bytes,2*1024*1024):
                raise MailError("IMAP server vrátil neúplný obsah zprávy; plné načtení není bezpečné")
            status, data=client.uid("FETCH",str(row.uid),"(UID BODY.PEEK[])")
            parts=[x for x in (data or []) if isinstance(x,tuple) and len(x)>1 and isinstance(x[0],bytes) and isinstance(x[1],bytes)]
            if status!="OK" or len(parts)!=1:
                raise MailError("IMAP server vrátil neúplný obsah zprávy")
            prefix, raw=parts[0]
            match=re.search(rb"\\bUID (\\d+)\\b",prefix,re.I)
            if not match or int(match.group(1))!=row.uid or len(raw)!=n:
                raise MailError("IMAP server nepotvrdil celý obsah zprávy")
            return raw
        payload = bytearray()
        offset = 0
        while offset < max_bytes:
            length = min(MIME_CHUNK_SIZE, max_bytes - offset)
            status, response = client.uid("FETCH", str(row.uid),
                                          f"(BODY.PEEK[]<{offset}.{length}>)")
            if status != "OK":
                raise MailError("IMAP server odmítl načíst obsah zprávy")
            parts = [item for item in response or [] if isinstance(item, tuple)
                     and len(item) > 1 and isinstance(item[1], bytes)]
            if len(parts) != 1:
                return full_small_message()
            prefix, chunk = parts[0]
            match = re.search(rb"\bUID\s+(\d+)\b", prefix if isinstance(prefix, bytes) else b"", re.I)
            if match and int(match.group(1)) != row.uid:
                raise MailError("IMAP odpověď se netýká vybrané zprávy")
            if not chunk or len(chunk) > length:
                return full_small_message()
            payload.extend(chunk)
            offset += len(chunk)
            if len(chunk) < length:
                break
            if row.size_bytes and offset >= row.size_bytes:
                break
        if row.size_bytes and len(payload) != row.size_bytes:
            return full_small_message()
        if len(payload) >= max_bytes and (not row.size_bytes or row.size_bytes > len(payload)):
            raise MailError("Zpráva překračuje bezpečný limit 30 MB")
        return bytes(payload)
    except MailError:
        raise
    except Exception:
        raise MailError("Načtení MIME z IMAP selhalo. Zkuste znovu po obnovení schránky.") from None
    finally:
        try:
            client.logout()
        except Exception:
            pass


def preview_message(box, row, key, *, show_images=False, folder_name="INBOX"):
    """Safe MIME preview; decode only in request memory, never in MariaDB."""
    raw = fetch_message_mime(box, row, key, folder_name=folder_name)
    return make_preview(raw, show_images=show_images)


def download_message_attachment(box, row, key, part_index, *, folder_name="INBOX"):
    """Return one user-requested MIME part, never persisted; strict index bounds."""
    from .mail_render import extract_attachment
    if not isinstance(part_index, int) or part_index < 0 or part_index > 99:
        raise MailError("Neplatný identifikátor přílohy")
    raw = fetch_message_mime(box, row, key, folder_name=folder_name)
    return extract_attachment(raw, part_index)


def _parse_addresses(value, *, required=False):
    """Validate recipients; refuse header injection and large fanout."""
    if not value or not value.strip():
        if required:
            raise MailError("Zadejte příjemce")
        return []
    if any(c in value for c in "\r\n") or len(value) > 1500:
        raise MailError("Neplatný seznam příjemců")
    result = []
    for _, addr in getaddresses([value.replace(";", ",")]):
        if not addr or not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", addr) or len(addr) > 254:
            raise MailError("Zkontrolujte formát adres příjemců")
        result.append(addr)
    if (required and not result) or len(result) > 25:
        raise MailError("Vyberte 1–25 příjemců")
    return list(dict.fromkeys(result))


def validate_recipients(to, cc="", bcc=""):
    """Pure input validation, before recording the first SMTP attempt."""
    result = []
    for value, label, required in ((to, "Komu", True), (cc, "Kopie", False),
                                   (bcc, "Skrytá kopie", False)):
        try:
            result.append(_parse_addresses(value, required=required))
        except MailError as ex:
            raise MailError(f"{label}: {ex}") from None
    if sum(len(group) for group in result) > 25:
        raise MailError("Nejvýše 25 příjemců dohromady")
    return tuple(result)


def send_composed(box, key, to, cc, bcc, subject, body, *,
                  reply_message_id=None, attachments=None,
                  signature_html="", quoted_original=""):
    """Only explicit SMTP send. No retry if delivery outcome is uncertain."""
    primary, copy, blind = validate_recipients(to, cc, bcc)
    if not subject or len(subject) > 500 or any(c in subject for c in "\r\n"):
        raise MailError("Neplatný předmět")
    if not body.strip() or len(body) > 100000:
        raise MailError("Text zprávy chybí nebo překračuje limit")
    if any(c in box.address for c in "\r\n"):
        raise MailError("Neplatná adresa odesílatele")
    validate_mail_host(box.smtp_host)
    if box.smtp_port not in (465, 587):
        raise MailError("SMTP vyžaduje TLS na portu 465 nebo 587")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = box.address, ", ".join(primary), subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    if copy:
        msg["Cc"] = ", ".join(copy)
    if reply_message_id:
        if len(reply_message_id) > 250 or any(c in reply_message_id for c in "\r\n") or not (
            reply_message_id.startswith("<") and reply_message_id.endswith(">")
        ):
            raise MailError("Neplatná reference původního e-mailu")
        msg["In-Reply-To"] = reply_message_id
        msg["References"] = reply_message_id
    if signature_html or quoted_original:
        # Import here to keep the transport adapter independent from HTML helpers.
        from .mail_compose import outgoing_parts
        plain, rich = outgoing_parts(body, signature_html, quoted_original)
        msg.set_content(plain)
        msg.add_alternative(rich, subtype="html")
    else:
        msg.set_content(body)
    total_size = 0
    for name, data in attachments or []:
        total_size += len(data)
        if total_size > 10_000_000 or len(data) > 6_000_000:
            raise MailError("Přílohy přesahují limit 10 MB / 6 MB na soubor")
        filename = PurePath(name.replace("\\", "/")).name
        if not filename or len(filename) > 140 or any(c in filename for c in "\r\n\x00"):
            raise MailError("Neplatný název přílohy")
        msg.add_attachment(data, maintype="application", subtype="octet-stream", filename=filename)
    password = _mail_auth(box, key)
    recipients = list(dict.fromkeys(primary + copy + blind))
    try:
        if box.smtp_port == 465:
            with smtplib.SMTP_SSL(box.smtp_host, 465, timeout=20, context=ssl.create_default_context()) as smtp:
                _smtp_auth(smtp, box, password)
                smtp.send_message(msg, to_addrs=recipients)
        else:
            with smtplib.SMTP(box.smtp_host, 587, timeout=20) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                _smtp_auth(smtp, box, password)
                smtp.send_message(msg, to_addrs=recipients)
    except smtplib.SMTPAuthenticationError as ex:
        raise MailError("SMTP odmítlo přihlášení. Ověř SMTP login, heslo a nastavení portu 465/587.") from ex
    except smtplib.SMTPRecipientsRefused as ex:
        raise MailError("SMTP odmítlo alespoň jednoho příjemce. Zkontroluj adresy.") from ex
    except (ssl.SSLError, socket.timeout, TimeoutError, OSError) as ex:
        raise MailError("SMTP spojení selhalo nebo vypršelo; výsledek odeslání může být nejistý.") from ex
    except Exception as ex:
        raise MailError("SMTP odeslání není potvrzené; ověř doručení před opakováním") from ex
    return msg.as_bytes()


def send_plain(box, key, to_addr, subject, text):
    """One explicit, user-approved SMTP send. No automatic retry on uncertain outcome."""
    if "@" not in to_addr or any(x in to_addr for x in "\r\n"):
        raise MailError("Neplatná adresa příjemce")
    if any(c in subject for c in "\r\n") or any(c in box.address for c in "\r\n"):
        raise MailError("Neplatná hlavička zprávy")
    if len(subject) > 500 or len(text) > 100000:
        raise MailError("Zpráva překračuje limit")
    validate_mail_host(box.smtp_host)
    if box.smtp_port not in (465, 587):
        raise MailError("SMTP vyžaduje TLS na portu 465 nebo 587")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = box.address, to_addr, subject
    msg.set_content(text)
    password = _mail_auth(box, key)
    try:
        if box.smtp_port == 465:
            with smtplib.SMTP_SSL(box.smtp_host, 465, timeout=20, context=ssl.create_default_context()) as smtp:
                _smtp_auth(smtp, box, password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(box.smtp_host, 587, timeout=20) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                _smtp_auth(smtp, box, password)
                smtp.send_message(msg)
    except Exception as ex:
        raise MailError("SMTP odeslání není potvrzené; ověřte schránku před opakováním") from ex