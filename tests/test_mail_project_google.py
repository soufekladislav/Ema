from sqlalchemy.orm import Session
from sqlalchemy import select
from cryptography.fernet import Fernet
from ema.models import Mailbox, MailMessage, Membership, ProjectGrant
from ema.mail_service import encrypt_password, decrypt_mailbox_credential
from ema import google_mail
from tests.test_navigation import login, csrf, web_client
from tests.test_mail_v1 import seeded

def test_mail_project_cross_company_and_guest_acl(seeded):
    c=seeded; ids=c.application.ids
    mid=c.ids_v1["message"]; path=f"/org/{ids['org']}/mail/message/{mid}/link"
    login(c,"owner")
    assert c.post(path,data={"csrf_token":csrf(c),"project_id":ids["secret_project"]}).status_code==403
    with Session(c.application.extensions["ema_engine"]) as db:
        db.add(Membership(user_id=ids["owner"],organization_id=ids["secret_org"],role="owner"))
        db.add(ProjectGrant(project_id=ids["secret_project"],user_id=ids["guest"],role="viewer"))
        db.commit()
    assert c.post(path,data={"csrf_token":csrf(c),"project_id":ids["secret_project"]}).status_code==302
    with Session(c.application.extensions["ema_engine"]) as db:
        m=db.get(MailMessage,mid)
        assert m.project_id==ids["secret_project"] and m.mailbox_id==c.ids_v1["box"]
    assert b"Please send offer" in c.get(f"/project/{ids['secret_project']}").data
    guest=c.application.test_client(); login(guest,"guest")
    assert b"Please send offer" not in guest.get(f"/project/{ids['secret_project']}").data
    assert guest.post(path,data={"csrf_token":csrf(guest),"project_id":""}).status_code==403
    assert c.post(path,data={"csrf_token":csrf(c),"project_id":""}).status_code==302
    assert c.post(f"/project/{ids['secret_project']}/members/{ids['guest']}/remove",data={"csrf_token":csrf(c)}).status_code==302
    assert guest.get(f"/project/{ids['secret_project']}").status_code==403

def test_gmail_oauth_preserves_mailbox_and_validates_state(seeded,monkeypatch):
    c=seeded; oid=c.application.ids["org"]; bid=c.ids_v1["box"]
    key=Fernet.generate_key().decode(); c.application.config["MAIL_ENCRYPTION_KEY"]=key
    with Session(c.application.extensions["ema_engine"]) as db:
        box=db.get(Mailbox,bid)
        box.imap_host="imap.gmail.com"; box.smtp_host="smtp.gmail.com"
        box.smtp_username=box.username=box.address
        box.credential=encrypt_password("old-password",key); db.commit()
    monkeypatch.setenv("EMA_GOOGLE_CLIENT_ID","test-client")
    monkeypatch.setenv("EMA_GOOGLE_CLIENT_SECRET","test-secret")
    monkeypatch.setattr(google_mail,"exchange",lambda code,verifier,box:"test-refresh")
    login(c,"owner"); path=f"/org/{oid}/mail/{bid}/google"
    response=c.post(path,data={"csrf_token":csrf(c)})
    assert response.status_code==303 and response.location.startswith("https://accounts.google.com/")
    assert c.get("/mail/google/callback?state=bad&code=x").status_code==400
    c.post(path,data={"csrf_token":csrf(c)})
    with c.session_transaction() as state:
        pending=state["gmail_oauth"]["state"]
    response=c.get("/mail/google/callback",query_string={"state":pending,"code":"code"})
    assert response.status_code==303
    with Session(c.application.extensions["ema_engine"]) as db:
        box=db.get(Mailbox,bid)
        assert google_mail.is_oauth(box) and decrypt_mailbox_credential(box,key)=="test-refresh"
        assert "test-refresh" not in box.credential
        assert db.get(MailMessage,c.ids_v1["message"]).mailbox_id==bid
    assert c.get("/mail/google/callback",query_string={"state":pending,"code":"code"}).status_code==400

def test_google_token_never_sent_to_other_server(monkeypatch):
    from types import SimpleNamespace
    from ema.mail_service import _mail_auth, MailError
    import pytest
    key=Fernet.generate_key().decode()
    box=SimpleNamespace(credential=google_mail.PREFIX+encrypt_password("refresh",key),
                        address="a@gmail.com", username="a@gmail.com", smtp_username="a@gmail.com",
                        imap_host="other.example", smtp_host="smtp.gmail.com", imap_port=993,smtp_port=465)
    monkeypatch.setattr(google_mail,"access_token",lambda _:pytest.fail("must not refresh"))
    with pytest.raises(MailError):
        _mail_auth(box,key)


def test_google_identity_must_match_existing_mailbox(monkeypatch):
    from types import SimpleNamespace
    import pytest
    monkeypatch.setenv("EMA_GOOGLE_CLIENT_ID","test-client")
    monkeypatch.setenv("EMA_GOOGLE_CLIENT_SECRET","test-secret")
    box=SimpleNamespace(address="a@gmail.com",username="a@gmail.com",smtp_username="a@gmail.com",
                        imap_host="imap.gmail.com",smtp_host="smtp.gmail.com",imap_port=993,smtp_port=465)
    monkeypatch.setattr(google_mail,"_token",lambda fields:{"access_token":"access","refresh_token":"refresh"})
    monkeypatch.setattr(google_mail,"_json",lambda req:{"email":"b@gmail.com","email_verified":True})
    with pytest.raises(google_mail.GoogleOAuthError):
        google_mail.exchange("code","verifier",box)
    monkeypatch.setattr(google_mail,"_json",lambda req:{"email":"a@gmail.com","email_verified":True})
    assert google_mail.exchange("code","verifier",box)=="refresh"

def test_xoauth2_transport_uses_bearer_not_password(monkeypatch):
    from types import SimpleNamespace
    from ema.mail_service import _connect, _smtp_auth
    key=Fernet.generate_key().decode()
    box=SimpleNamespace(credential=google_mail.PREFIX+encrypt_password("refresh",key),
                        address="a@gmail.com",username="a@gmail.com",smtp_username="a@gmail.com",
                        imap_host="imap.gmail.com",smtp_host="smtp.gmail.com",imap_port=993,smtp_port=465)
    monkeypatch.setattr(google_mail,"access_token",lambda refresh:"access")
    monkeypatch.setattr("ema.mail_service.validate_mail_host",lambda host:host)
    class Imap:
        def authenticate(self, mechanism, callback):
            assert mechanism=="XOAUTH2"
            assert callback(b"")==b"user=a@gmail.com\x01auth=Bearer access\x01\x01"
            assert callback(b"error")==b""
        def login(self,*args):raise AssertionError("password login")
    class Smtp:
        def auth(self, mechanism, callback):
            assert mechanism=="XOAUTH2"
            assert callback()=="user=a@gmail.com\x01auth=Bearer access\x01\x01"
            assert callback(b"error")==""
        def login(self,*args):raise AssertionError("password login")
    imap=Imap()
    monkeypatch.setattr("ema.mail_service.imaplib.IMAP4_SSL",lambda *a,**kw:imap)
    assert _connect(box,key) is imap
    _smtp_auth(Smtp(),box,"access")
