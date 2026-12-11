from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
import json
from sqlalchemy.orm import Session
from ema.operational_manifest import build, write, mailbox_evidence
from ema.models import Mailbox, MailboxConnectionCheck
from tests.test_navigation import web_client, login

ROOT=Path(__file__).resolve().parents[1]

def test_ops_export_real_schema_and_private_file(web_client,tmp_path,monkeypatch):
    monkeypatch.delenv("KAREL_FEEDBACK_KEY",raising=False)
    monkeypatch.delenv("KAREL_FEEDBACK_URL",raising=False)
    with Session(web_client.application.extensions["ema_engine"]) as db:
        report=build(db,ROOT,web_client.application.config,"staging")
    assert report["schema"]=="fresh.app.operations.v1"
    assert report["database"]==report["database_schema"]=="verified"
    assert report["integrations"]["fresh_feedback"]["state"]=="not_configured"
    assert report["integrations"]["imap"]["state"]=="not_configured"
    assert report["standards"]["fresh-form"]=="1.0.0"
    assert "owner@example.cz" not in json.dumps(report)
    target=write(tmp_path,report)
    assert target.stat().st_mode & 0o077==0
    assert json.loads(target.read_text())==report

def test_mail_check_requires_all_active_mailboxes_and_fresh_evidence(web_client):
    now=datetime.now(timezone.utc)
    ids=web_client.application.ids
    with Session(web_client.application.extensions["ema_engine"]) as db:
        a=Mailbox(organization_id=ids["org"],owner_id=ids["owner"],label="a",address="a@example.cz",username="a",imap_host="imap.example.cz",smtp_host="smtp.example.cz",credential="test-cipher")
        b=Mailbox(organization_id=ids["org"],owner_id=ids["owner"],label="b",address="b@example.cz",username="b",imap_host="imap.example.cz",smtp_host="smtp.example.cz",credential="test-cipher")
        db.add_all([a,b]);db.flush()
        db.add(MailboxConnectionCheck(mailbox_id=a.id,imap_ok=True,smtp_ok=True,checked_at=now.replace(tzinfo=None)))
        db.flush()
        assert mailbox_evidence(db,now)["imap"]["state"]=="partial"
        db.add(MailboxConnectionCheck(mailbox_id=b.id,imap_ok=True,smtp_ok=False,checked_at=now.replace(tzinfo=None)))
        db.flush()
        assert mailbox_evidence(db,now)["imap"]["state"]=="verified"
        assert mailbox_evidence(db,now)["smtp"]["state"]=="failed"
        assert mailbox_evidence(db,now+timedelta(days=2))["imap"]["state"]=="unverified"

def test_form_assets_login_account_admin(web_client):
    client=web_client
    page=client.get("/login").get_data(as_text=True)
    assert "fresh-form-v1.js" in page and "fresh-form-v1.css" in page
    assert 'type="password"' in page
    assert client.get("/static/fresh-form-v1.js").status_code==200
    login(client,"owner")
    page=client.get("/account").get_data(as_text=True)
    assert "fresh-form-v1.js" in page and 'name="current_password"' in page
    assert "secure-password-c" not in page
    client2=client.application.test_client()
    login(client2,"admin")
    page=client2.get("/superadmin").get_data(as_text=True)
    assert "Centrální manifest a diagnostika" in page
    assert "https://aiengine.freshcrackers.cz/admin/diagnostics" in page
    assert "fresh-form-v1.js" in page and 'type="password"' in page
