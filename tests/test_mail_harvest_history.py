"""Issue #98: deterministic fake IMAP, privacy and resumable CRM provenance."""
from datetime import datetime
from sqlalchemy import select
from sqlalchemy.orm import Session
import pytest

from ema.models import Mailbox, Contact, ContactOrigin, MailHarvestCursor, MailHarvestReview
from ema.mail_harvest import (
    clean_address, extract_address_candidates, harvest_mailbox,
    _message_category,
)
from tests.test_navigation import web_client, login
from email.parser import BytesHeaderParser
from email.policy import default


class FakeIMAP:
    def __init__(self, *, fail_at=None, validity=7):
        self.fail_at, self.validity = fail_at, validity
        self.folder = "INBOX"
        self.closed = False
        self.fetches = []
        self.raw = {
            "INBOX": {
                1: b"From: Client One <client@example.net>\r\nTo: team@fresh.cz\r\nDate: Mon, 30 Nov 2026 10:00:00 +0100\r\n\r\n",
                2: b"From: Offers <newsletter@offers.example>\r\nTo: team@fresh.cz\r\nList-Unsubscribe: <mailto:leave@offers.example>\r\n\r\n",
                3: b"From: Robot <noreply@robot.example>\r\nTo: team@fresh.cz\r\n\r\n",
                4: b"From: Partner <person@partner.example>\r\nTo: team@fresh.cz\r\nCc: Another <other@partner.example>\r\n\r\n",
            },
            "Sent": {
                1: b"From: team@fresh.cz\r\nTo: Client One <client@example.net>, Buyer <buyer@example.net>\r\n\r\n",
            },
            "Junk": {1: b"From: Junk <garbage@example.net>\r\nTo: team@fresh.cz\r\n\r\n"},
        }

    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\Sent) "/" "Sent"',
            b'(\\Junk) "/" "Junk"',
        ]

    def select(self, name, readonly=False):
        assert readonly is True
        self.folder = name.strip('"')
        return "OK", [str(len(self.raw[self.folder])).encode()]

    def response(self, name):
        assert name == "UIDVALIDITY"
        return "OK", [str(self.validity).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(str(x).encode() for x in self.raw[self.folder])]
        assert command == "FETCH"
        uid = int(args[0])
        assert "HEADER.FIELDS" in args[1] and "BODY.PEEK" in args[1]
        self.fetches.append((self.folder, uid))
        if self.fail_at == (self.folder, uid):
            return "NO", []
        return "OK", [(b"1 (BODY[HEADER.FIELDS] {100}", self.raw[self.folder][uid]), b")"]

    def logout(self):
        self.closed = True


def add_box(db, org, owner, *, addr="team@fresh.cz"):
    box = Mailbox(organization_id=org, owner_id=owner, label="CRM source",
                  address=addr, username=addr, imap_host="imap.test.example",
                  imap_port=993, smtp_host="smtp.test.example",
                  smtp_port=465, credential="test-token")
    db.add(box)
    db.commit()
    return box


def test_history_all_folders_resume_and_exclude_newsletters(web_client, monkeypatch):
    client = web_client
    with Session(client.application.extensions["ema_engine"]) as db:
        box = add_box(db, client.application.ids["org"], client.application.ids["owner"])
        mail = FakeIMAP()
        monkeypatch.setattr("ema.mail_harvest._connect", lambda *args: mail)
        cache = {}
        first = harvest_mailbox(db, box, "key", budget=2, batch_size=2, cache=cache)
        assert first["scanned"] == 2 and not first["complete"]
        second = harvest_mailbox(db, box, "key", budget=3, batch_size=2, cache=cache)
        assert second["scanned"] >= 2
        third = harvest_mailbox(db, box, "key", budget=20, batch_size=20, cache=cache)
        assert third["complete"]
        assert not any(name == "Junk" for name, _ in mail.fetches)
        saved = db.scalars(select(Contact).where(Contact.organization_id == box.organization_id)).all()
        assert {c.email for c in saved} == {
            "client@example.net", "person@partner.example",
            "other@partner.example", "buyer@example.net",
        }
        assert "team@fresh.cz" not in {c.email for c in saved}
        found = db.scalars(select(ContactOrigin).where(ContactOrigin.source_kind == "mail_correspondent")).all()
        assert {o.source_site for o in found} == {f"IMAP mailbox #{box.id}"}
        reviews = db.scalars(select(MailHarvestReview)).all()
        assert {r.email for r in reviews} == {"newsletter@offers.example", "noreply@robot.example"}
        assert {r.reason for r in reviews} == {"newsletter", "automated"}
        # Another pass re-reads no old header and creates no duplicates.
        repeat = harvest_mailbox(db, box, "key", budget=20, batch_size=20, cache={})
        assert repeat["scanned"] == 0
        assert db.query(Contact).filter(Contact.organization_id == box.organization_id).count() == 4


def test_rollback_cursor_when_one_fetch_fails(web_client, monkeypatch):
    client = web_client
    with Session(client.application.extensions["ema_engine"]) as db:
        box = add_box(db, client.application.ids["org"], client.application.ids["owner"])
        bad = FakeIMAP(fail_at=("INBOX", 2))
        monkeypatch.setattr("ema.mail_harvest._connect", lambda *args: bad)
        with pytest.raises(Exception):
            harvest_mailbox(db, box, "key", budget=10, batch_size=10, cache={})
        assert db.query(Contact).filter(Contact.organization_id == box.organization_id).count() == 0
        assert db.query(MailHarvestCursor).count() == 0
        good = FakeIMAP()
        monkeypatch.setattr("ema.mail_harvest._connect", lambda *args: good)
        result = harvest_mailbox(db, box, "key", budget=10, batch_size=10, cache={})
        assert result["contacts"] == 4
        assert db.query(Contact).filter(Contact.organization_id == box.organization_id).count() == 4


def test_same_address_is_separate_per_owner_company(web_client, monkeypatch):
    client = web_client
    with Session(client.application.extensions["ema_engine"]) as db:
        box1 = add_box(db, client.application.ids["org"], client.application.ids["owner"])
        box2 = add_box(db, client.application.ids["secret_org"], client.application.ids["owner"],
                       addr="different@fresh.cz")
        monkeypatch.setattr("ema.mail_harvest._connect", lambda *args: FakeIMAP())
        harvest_mailbox(db, box1, "key", budget=50, batch_size=50)
        harvest_mailbox(db, box2, "key", budget=50, batch_size=50)
        matches = db.scalars(select(Contact).where(Contact.email == "client@example.net")).all()
        assert len(matches) == 2
        assert {c.organization_id for c in matches} == {
            client.application.ids["org"], client.application.ids["secret_org"]}
    login(client, "owner")
    html = client.get("/database").get_data(as_text=True)
    assert "Kontakty z e-mailů" in html
    assert "Zpracováno hlaviček:" in html
    assert "Kontakty celkem" in html
    assert "K prověření:" in html
    assert "mail_correspondent" in html
    assert "team@fresh.cz" not in html


def test_filters_are_conservative_and_do_not_reject_normal_business_inboxes():
    raw = b"From: Offers <news@example.net>\r\nTo: info@partner.example\r\nList-Id: list.example\r\n\r\n"
    header = BytesHeaderParser(policy=default).parsebytes(raw)
    assert _message_category(header) == "newsletter"
    assert all(r == "newsletter" for _, _, r in extract_address_candidates(header, set()))
    normal = BytesHeaderParser(policy=default).parsebytes(
        b"From: info@example.org\r\nTo: sales@fresh.cz\r\n\r\n")
    assert extract_address_candidates(normal, {"sales@fresh.cz"}) == [
        ("info@example.org", "info", "")]
    assert clean_address("bad-value") == ""
