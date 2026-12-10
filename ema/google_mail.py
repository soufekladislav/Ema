"""Gmail OAuth transport. Google access and refresh tokens never enter logs or templates."""
import base64
import hashlib
import json
import os
import secrets
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

PREFIX = "google-oauth:"
SCOPE = "https://mail.google.com/"
DEFAULT_REDIRECT = "https://hub.freshcrackers.cz/mail/google/callback"

class GoogleOAuthError(Exception):
    pass

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def config():
    cid = os.getenv("EMA_GOOGLE_CLIENT_ID", "").strip()
    secret = os.getenv("EMA_GOOGLE_CLIENT_SECRET", "").strip()
    redirect = os.getenv("EMA_GOOGLE_REDIRECT_URI", DEFAULT_REDIRECT).strip()
    uri = urlsplit(redirect)
    if not cid or not secret or uri.scheme != "https" or not uri.hostname or uri.username or uri.password or uri.query or uri.fragment or uri.path != "/mail/google/callback":
        raise GoogleOAuthError("Google OAuth zatím není nakonfigurováno.")
    return cid, secret, redirect

def configured():
    try:
        config()
        return True
    except (GoogleOAuthError, ValueError):
        return False

def is_oauth(box):
    return str(getattr(box, "credential", "") or "").startswith(PREFIX)

def is_gmail(box):
    return (str(getattr(box, "imap_host", "")).lower() == "imap.gmail.com"
            and str(getattr(box, "smtp_host", "")).lower() == "smtp.gmail.com"
            and getattr(box, "imap_port", 993) == 993
            and getattr(box, "smtp_port", 465) in (465,587))

def validate_target(box):
    # A token must never be delivered to a configurable third-party host.
    address = str(box.address or "").strip().lower()
    if not is_gmail(box) or not address or str(box.username or "").strip().lower() != address or str(getattr(box,"smtp_username","") or box.username).strip().lower() != address:
        raise GoogleOAuthError("Google OAuth vyžaduje servery Gmail a shodnou adresu a přihlašovací jména.")
    return address

def start(box):
    cid, _, redirect = config()
    address = validate_target(box)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    query = urlencode({"client_id": cid, "redirect_uri": redirect, "response_type": "code",
                       "scope": "openid email " + SCOPE, "access_type": "offline",
                       "prompt": "consent", "login_hint": address, "state": state,
                       "code_challenge": challenge, "code_challenge_method": "S256"})
    return state, verifier, "https://accounts.google.com/o/oauth2/v2/auth?" + query

def _json(request):
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            data = json.loads(response.read(65537))
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except Exception:
        raise GoogleOAuthError("Google autorizaci se nepodařilo ověřit nebo obnovit. Připoj Google účet znovu.") from None

def _token(fields):
    cid, secret, _ = config()
    req = Request("https://oauth2.googleapis.com/token",
                  data=urlencode({**fields,"client_id":cid,"client_secret":secret}).encode("ascii"),
                  headers={"Content-Type":"application/x-www-form-urlencoded","Accept":"application/json"})
    result = _json(req)
    access = result.get("access_token")
    if not isinstance(access, str) or not access or any(c in access for c in "\r\n\x01"):
        raise GoogleOAuthError("Google nevydal platný přístupový token.")
    scope = result.get("scope")
    if scope is not None and (not isinstance(scope,str) or SCOPE not in scope.split()):
        raise GoogleOAuthError("Google nepovolil přístup k poště.")
    return result

def exchange(code, verifier, box):
    _, _, redirect = config()
    expected = validate_target(box)
    result = _token({"grant_type":"authorization_code","code":code,
                     "code_verifier":verifier,"redirect_uri":redirect})
    info = _json(Request("https://openidconnect.googleapis.com/v1/userinfo",
                         headers={"Authorization":"Bearer "+result["access_token"],"Accept":"application/json"}))
    email = info.get("email")
    if info.get("email_verified") is not True or not isinstance(email,str) or email.strip().lower() != expected:
        raise GoogleOAuthError("Byl vybrán jiný Google účet. Připoj přesně adresu této schránky.")
    refresh = result.get("refresh_token")
    if not isinstance(refresh,str) or not refresh or len(refresh)>8192:
        raise GoogleOAuthError("Google nevydal obnovovací token. Zopakuj autorizaci.")
    return refresh

def access_token(refresh):
    return _token({"grant_type":"refresh_token","refresh_token":refresh})["access_token"]

def sasl(user, token):
    if any(c in user or c in token for c in "\r\n\x01"):
        raise GoogleOAuthError("Neplatná Google autentizace.")
    return "user=" + user + "\x01auth=Bearer " + token + "\x01\x01"
