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
    assert search("Jan", boxes[1]).status_code == 403
    assert search("example.cz", boxes[0]).json["results"][0]["subject"] == "Visible"
    assert client.post("/mail/search",json={"q":"Jan"}).status_code == 400
    assert b"ema-mail-search" in client.get("/mail").data
    login(client, "guest")
    assert search("Jan").json["results"] == []
