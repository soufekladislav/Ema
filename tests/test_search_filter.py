from types import SimpleNamespace
import pytest
from ema.mail_service import fetch_message_mime, MailError
from tests.test_mail_v1 import seeded
from tests.test_navigation import login, csrf, web_client

def test_full_filter_uses_same_message_rows_and_subject(seeded,monkeypatch):
    client=seeded
    login(client,"owner")
    monkeypatch.setattr("ema.web.search_body",lambda *a,**kw:([],[]))
    result=client.post("/mail/search",json={"q":"offer"},headers={"X-CSRF-Token":csrf(client)})
    assert result.status_code==200 and result.json["results"][0]["subject"]=="Please send offer"
    page=client.get("/mail?q=offer")
    assert page.status_code==200 and b"Please send offer" in page.data
    assert b'data-search-active="true"' in page.data
    assert b'name="q" value="offer"' in page.data
    assert b"Private" not in page.data
    assert b"Please send offer" not in client.get("/mail?q=missing").data

def test_body_filter_can_return_non_header_match(seeded,monkeypatch):
    from ema.models import MailMessage
    client=seeded
    login(client,"owner")
    monkeypatch.setattr("ema.web.search_body",lambda *a,**kw:([MailMessage.id==client.ids_v1["message"]],["Partial"]))
    page=client.get("/mail?q=body-only")
    assert page.status_code==200 and b"Please send offer" in page.data and b"Partial" in page.data

def test_mime_small_fallback_checks_fresh_size_and_uid(monkeypatch):
    raw=b"Subject: Test\r\n\r\nHello"
    class IMAP:
        def select(self,*a,**kw):return "OK",[b"1"]
        def response(self,*a):return None,[b"9"]
        def uid(self,cmd,uid,query):
            if query.startswith("(BODY.PEEK"):return "OK",[b"unexpected"]
            if query=="(UID RFC822.SIZE)":return "OK",[b"1 (UID 11 RFC822.SIZE "+str(len(raw)).encode()+b")"]
            return "OK",[(b"1 (UID 11 BODY[] {20}",raw),b")"]
        def logout(self):pass
    monkeypatch.setattr("ema.mail_service._connect",lambda *a:IMAP())
    box=SimpleNamespace(id=1)
    row=SimpleNamespace(mailbox_id=1,moved=False,size_bytes=len(raw),uidvalidity=9,uid=11)
    assert fetch_message_mime(box,row,"key")==raw
    with pytest.raises(MailError):
        fetch_message_mime(box,row,"key",max_bytes=5)


def test_preview_failure_is_recorded_without_private_data(seeded,monkeypatch):
    from sqlalchemy.orm import Session
    from sqlalchemy import select
    from ema.models import OpsIncident
    client=seeded
    login(client,"owner")
    def fail(*args,**kwargs):
        raise MailError("private-example")
    monkeypatch.setattr("ema.web.preview_message",fail)
    from flask import url_for
    with client.application.test_request_context():
        url=url_for("mail_quick_preview",mail_id=client.ids_v1["message"])
    assert client.get(url).status_code==422
    with Session(client.application.extensions["ema_engine"]) as db:
        incident=db.scalar(select(OpsIncident).where(OpsIncident.category=="mail_preview_failed"))
        assert incident is not None and incident.endpoint=="mail_quick_preview"


def test_remote_search_indexes_older_matches_in_batches_without_trash(seeded,monkeypatch):
    from sqlalchemy.orm import Session
    from sqlalchemy import select
    from ema.models import MailFolder,MailMessage
    from tests.test_mail_folders import FakeImap
    class SearchImap(FakeImap):
        def response(self,name):return "UIDVALIDITY",[b"9"]
        def uid(self,action,*args):
            if action=="SEARCH" and "TEXT" in args:
                return "OK",[b" ".join(str(i).encode() for i in range(1,121))]
            return super().uid(action,*args)
    fake=SearchImap(count=120)
    monkeypatch.setattr("ema.mail_search._connect",lambda *a:fake)
    client=seeded
    login(client,"owner")
    with Session(client.application.extensions["ema_engine"]) as db:
        trash=MailFolder(mailbox_id=client.ids_v1["box"],name="Trash",uidvalidity=9,special_use=r"\Trash")
        db.add(trash);db.flush()
        db.add(MailMessage(mailbox_id=trash.mailbox_id,folder_id=trash.id,uidvalidity=9,uid=99,
                           subject="Do not show trash",sender="body-only@example.cz"))
        db.commit()
    url="/mail?box="+str(client.ids_v1["box"])+"&q=body-only"
    page=client.get(url)
    assert page.status_code==200 and b"120 shod" in page.data and b"69" in page.data
    assert b"Do not show trash" not in page.data
    assert b"Test item 120" in page.data
    client.get(url);page=client.get(url)
    assert b"120 shod" in page.data
    with Session(client.application.extensions["ema_engine"]) as db:
        inbox=db.scalar(select(MailFolder).where(MailFolder.mailbox_id==client.ids_v1["box"],MailFolder.name=="INBOX"))
        assert len(db.scalars(select(MailMessage).where(MailMessage.folder_id==inbox.id)).all())==120
    assert not fake.moved and not fake.deleted

def test_typography_is_global_and_versioned(seeded):
    client=seeded
    login(client,"owner")
    for path in ("/mail","/account","/projects","/tasks"):
        assert b"fresh-typography-v1.css" in client.get(path).data
    css=client.get("/static/fresh-typography-v1.css").data
    assert b"--fc-type-meta:12px" in css and b"--fc-type-base:14px" in css
