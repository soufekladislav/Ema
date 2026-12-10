from sqlalchemy.orm import Session
from ema.models import Mailbox, MailFolder, MailMessage
from tests.test_navigation import web_client, login, csrf

def test_mail_sender_search_respects_acl_and_literal_wildcards(web_client):
    client = web_client
    with Session(client.application.extensions["ema_engine"]) as db:
        ids = client.application.ids
        boxes = []
        for org, label in [(ids["org"], "Visible"), (ids["secret_org"], "Secret")]:
            box = Mailbox(organization_id=org, owner_id=ids["owner"] if label=="Visible" else ids["admin"],
                          label=label, address=label+"@example.cz", username=label,
                          imap_host="imap.example.cz", smtp_host="smtp.example.cz", credential="dummy")
            db.add(box); db.flush()
            folder = MailFolder(mailbox_id=box.id, name="INBOX", uidvalidity=1)
            db.add(folder); db.flush()
            db.add(MailMessage(mailbox_id=box.id, folder_id=folder.id, uid=1, uidvalidity=1,
                               sender="Jan Novak <jan@example.cz>", subject=label))
            boxes.append(box.id)
        db.commit()
    login(client, "owner")
    def search(q, box=None):
        return client.post("/mail/search", json={"q":q,"box":box}, headers={"X-CSRF-Token":csrf(client)})
    response=search("JAN")
    assert response.status_code == 200
    assert [r["subject"] for r in response.json["results"]] == ["Visible"]
    assert response.headers["Cache-Control"] == "no-store"
    assert search("ja%").json["results"] == []
    assert search("J").json["results"] == []
    assert client.post("/mail/search", json=[], headers={"X-CSRF-Token":csrf(client)}).status_code == 400
    assert search("Jan", boxes[1]).status_code == 403
    assert search("example.cz", boxes[0]).json["results"][0]["subject"] == "Visible"
    assert client.post("/mail/search",json={"q":"Jan"}).status_code == 400
    assert b"ema-mail-search" in client.get("/mail").data
    client = client.application.test_client()
    login(client, "guest")
    with client.session_transaction() as state:
        assert state["uid"] == client.application.ids["guest"]
    assert search("Jan").json["results"] == []
    assert search("Jan", boxes[0]).status_code == 403


def test_check_mail_credentials_is_read_only_and_returns_failure(web_client):
    from cryptography.fernet import Fernet
    from ema.mail_service import encrypt_password
    from sqlalchemy import select
    app = web_client.application
    key = Fernet.generate_key().decode("ascii")
    app.config["MAIL_ENCRYPTION_KEY"] = key
    with Session(app.extensions["ema_engine"]) as db:
        ids = app.ids
        credential = encrypt_password("do-not-output-this-password", key)
        valid = Mailbox(organization_id=ids["org"], owner_id=ids["owner"], label="Valid",
                        address="valid@example.cz", username="valid", imap_host="imap.example.cz",
                        smtp_host="smtp.example.cz", credential=credential)
        invalid = Mailbox(organization_id=ids["org"], owner_id=ids["owner"], label="Invalid",
                          address="invalid@example.cz", username="invalid", imap_host="imap.example.cz",
                          smtp_host="smtp.example.cz", credential="wrong-key")
        db.add_all([valid, invalid]); db.flush()
        good_id, bad_id = valid.id, invalid.id
        db.commit()
    result = app.test_cli_runner().invoke(args=["check-mail-credentials"])
    assert result.exit_code == 1
    assert f"Mailbox #{good_id}: decrypt OK" in result.output
    assert f"Mailbox #{bad_id}: decrypt FAILED" in result.output
    assert key not in result.output and credential not in result.output
    assert "do-not-output-this-password" not in result.output
    with Session(app.extensions["ema_engine"]) as db:
        assert db.get(Mailbox, good_id).credential == credential
        assert db.get(Mailbox, bad_id).credential == "wrong-key"
