"""Server-only Fresh AI Engine configuration, no credential ever reaches browser."""
from cryptography.fernet import InvalidToken
from .mail_service import encrypt_password, decrypt_password, MailError
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPRedirectHandler
from .models import AIEngineConnection


class AssistantError(Exception):
    """User-safe Engine connection failure; no credential in error output."""


def application_engine_key(db, encryption_key):
    """A single verified operator connector for every authorized Ema actor."""
    return reveal_connector_key(db.get(AIEngineConnection,1), encryption_key)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


def seal_connector_key(value, encryption_key):
    value = (value or "").strip()
    if not 20 <= len(value) <= 512 or any(c.isspace() for c in value):
        raise AssistantError("Vlož platný API klíč (20 až 512 znaků, bez mezer).")
    try:
        return encrypt_password(value, encryption_key)
    except (MailError, ValueError, InvalidToken):
        raise AssistantError("Na serveru není připravené bezpečné šifrování. Zkontroluj MAIL_ENCRYPTION_KEY.") from None


def reveal_connector_key(connection, encryption_key):
    if connection is None or not connection.encrypted_key or not connection.verified:
        raise AssistantError("AI Engine zatím nebyl připojen a ověřen v Superadminu.")
    try:
        return decrypt_password(connection.encrypted_key, encryption_key)
    except (MailError, InvalidToken, ValueError, UnicodeError):
        raise AssistantError("Uložený AI klíč nelze rozšifrovat. Ověř původní šifrovací klíč na serveru.") from None


def verify_connector_key(value, base_url):
    """Verify the actual Engine API without invoking a legacy chat or a model."""
    if base_url.rstrip("/")!="https://aiengine.freshcrackers.cz":
        raise AssistantError("Neplatná adresa AI Engine.")
    req=Request(base_url.rstrip("/")+"/v1/media/capabilities",headers={"Authorization":"Bearer "+value,"Accept":"application/json"})
    try:
        with build_opener(NoRedirect()).open(req,timeout=12) as res:
            if res.status!=200:raise AssistantError("AI Engine nepotvrdil klíč.")
        return True
    except (HTTPError,URLError,TimeoutError,ValueError):
        raise AssistantError("AI Engine odmítl klíč nebo není dostupný.") from None
