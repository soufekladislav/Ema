"""End-to-end AI Engine console + Boban-like shared private chat integration."""
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from ema.models import AIEngineConnection, AssistantThread, AssistantTurn, AssistantMessageAttempt
from tests.test_navigation import web_client, login, csrf


def test_ai_engine_superadmin_save_encrypt_verify_and_no_secret_in_page(web_client, monkeypatch):
    client = web_client
    app = client.application
    app.config["MAIL_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    login(client, "admin")
    token = "connector-key-" + "a" * 64
    page = client.get("/superadmin")
    assert page.status_code == 200
    assert b"ops-intelligence" in page.data
    response = client.post("/superadmin/intelligence/connect",
                           data={"csrf_token": csrf(client), "api_key": token})
    assert response.status_code == 302
    with Session(app.extensions["ema_engine"]) as db:
        conn = db.get(AIEngineConnection, 1)
        assert conn and not conn.verified
        assert token not in conn.encrypted_key
    assert token.encode() not in client.get("/superadmin").data
    assert token.encode() not in client.get("/internal/ops/manifest").data
    recorded = []
    monkeypatch.setattr("ema.web.verify_connector_key",
                        lambda key, base: (recorded.append((key, base)) or True))
    response = client.post("/superadmin/intelligence/verify",
                           data={"csrf_token": csrf(client)})
    assert response.status_code == 302
    assert recorded == [(token, "https://aiengine.freshcrackers.cz")]
    with Session(app.extensions["ema_engine"]) as db:
        saved = db.get(AIEngineConnection, 1)
        assert saved.verified and saved.check_status == "ok" and saved.checked_at


def test_non_admin_cannot_save_engine_credentials(web_client):
    client = web_client
    login(client, "owner")
    result = client.post("/superadmin/intelligence/connect",
                         data={"csrf_token": csrf(client),
                               "api_key": "bad-secret-key-" + "x" * 40})
    assert result.status_code == 403
    with Session(client.application.extensions["ema_engine"]) as db:
        assert db.get(AIEngineConnection, 1) is None


def test_chat_pairing_requires_admin_and_verified_operator_connector(web_client,monkeypatch):
    client=web_client
    login(client,"owner")
    assert client.post("/superadmin/intelligence/chat-pair",data={"csrf_token":csrf(client),"pair_code":"a"*43}).status_code==403
    client.post("/logout",data={"csrf_token":csrf(client)})
    login(client,"admin")
    from ema.ai_connection import AssistantError
    seen=[]
    def pair(code,db):
        seen.append(code)
        raise AssistantError("AI Engine zatím nebyl připojen.")
    monkeypatch.setattr("ema.fresh_integration.pair_with_chat",pair)
    assert client.post("/superadmin/intelligence/chat-pair",data={"csrf_token":csrf(client),"pair_code":"a"*43}).status_code==302
    assert seen==["a"*43]
    assert b'data-ema-chat-drawer' not in client.get("/").data
