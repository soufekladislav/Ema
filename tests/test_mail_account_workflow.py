from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session
from ema.models import Mailbox
from tests.test_navigation import web_client, login, csrf

def test_mail_settings_create_edit_and_access(web_client, monkeypatch):
    client=web_client
    client.application.config["MAIL_ENCRYPTION_KEY"]=Fernet.generate_key().decode()
    monkeypatch.setattr("ema.web.validate_mail_host", lambda host: host)
    login(client,"owner")
    oid=client.application.ids["org"]
    legacy=client.get("/mail/accounts")
    assert legacy.status_code==303 and legacy.location.endswith("/account#mail-accounts")
    page=client.get("/account")
    assert page.status_code==200 and "Připojit schránku".encode() in page.data
    payload={"csrf_token":csrf(client),"organization_id":str(oid),"address":"new@example.cz",
             "label":"New mailbox","password":"test-password","imap_host":"imap.example.cz",
             "smtp_host":"smtp.example.cz","smtp_port":"465"}
    denied=client.post("/mail/accounts",data={**payload,"organization_id":str(client.application.ids["secret_org"])})
    assert denied.status_code==403
    response=client.post("/mail/accounts",data=payload)
    assert response.status_code==302 and response.location.endswith("/edit")
    edit=response.location
    with Session(client.application.extensions["ema_engine"]) as db:
        b=db.scalar(select(Mailbox).where(Mailbox.address=="new@example.cz"))
        assert b.username==b.address and b.organization_id==oid
        boxid=b.id
        encrypted=b.credential
    assert client.get(edit).status_code==200
    assert client.post("/mail/accounts",data=payload).status_code==302
    response=client.post(edit,data={**payload,"username":"new@example.cz","password":""})
    assert response.status_code==302 and response.location==edit
    with Session(client.application.extensions["ema_engine"]) as db:
        assert db.get(Mailbox,boxid).credential==encrypted
        assert len(db.scalars(select(Mailbox).where(Mailbox.address=="new@example.cz")).all())==1
    guest=client.application.test_client()
    login(guest,"guest")
    assert b"new@example.cz" not in guest.get("/account").data
    assert guest.post("/mail/accounts",data={**payload,"csrf_token":csrf(guest)}).status_code==403
    assert guest.get(edit).status_code==403
