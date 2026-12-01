"""2026-12-01: EMA dashboard-first UX, self-service account and contextual AI."""
from pathlib import Path

from sqlalchemy.orm import Session
from werkzeug.security import check_password_hash

from ema.models import User
from tests.test_navigation import web_client, login, csrf

ROOT = Path(__file__).resolve().parents[1]


def test_dashboard_is_home_and_chat_remains_in_global_drawer(web_client):
    client = web_client
    login(client, "owner")
    result = client.get("/")
    assert result.status_code == 200
    html = result.get_data(as_text=True)
    assert "Pracovní nástěnka" in html
    assert "Nejbližší úkoly" in html
    assert 'data-ema-chat-drawer' in html
    assert 'data-page="home"' in html
    assert "ema-assistant-chat" not in html  # no second full-page chat
    assert 'data-ema-chat-open' in html
    detail = client.get(f"/project/{client.application.ids['project']}").get_data(as_text=True)
    assert 'data-page="project_detail"' in detail
    assert f'data-project="{client.application.ids["project"]}"' in detail
    assert 'data-page="mail_hub"' in client.get("/mail").get_data(as_text=True)


def test_logged_in_user_can_change_display_name_only_for_self(web_client):
    client = web_client
    login(client, "owner")
    owner_id = client.application.ids["owner"]
    guest_id = client.application.ids["guest"]
    assert client.post("/account/profile", data={"name": "Bez CSRF"}).status_code == 400
    assert client.post("/account/profile", data={
        "csrf_token": csrf(client), "name": " "
    }).status_code == 400
    result = client.post("/account/profile", data={
        "csrf_token": csrf(client), "name": "Nové zobrazované jméno"
    })
    assert result.status_code == 302
    assert result.headers["Location"].endswith("/account")
    assert "Nové zobrazované jméno" in client.get("/account").get_data(as_text=True)
    with Session(client.application.extensions["ema_engine"]) as db:
        assert db.get(User, owner_id).name == "Nové zobrazované jméno"
        assert db.get(User, guest_id).name == "Guest"
        assert db.get(User, owner_id).email == "owner@example.cz"


def test_password_change_needs_current_password_and_logs_out(web_client):
    client = web_client
    login(client, "owner")
    owner_id = client.application.ids["owner"]
    get_form = lambda: {"csrf_token": csrf(client), "current_password": "secure-password-c"}
    bad = client.post("/account/password", data={
        "csrf_token": csrf(client), "current_password": "wrong",
        "new_password": "long-new-password-789", "confirm_password": "long-new-password-789",
    })
    assert bad.status_code == 302
    with Session(client.application.extensions["ema_engine"]) as db:
        assert check_password_hash(db.get(User, owner_id).password_hash, "secure-password-c")
    mismatch = client.post("/account/password", data={
        **get_form(), "new_password": "long-new-password-789",
        "confirm_password": "different-long-password",
    })
    assert mismatch.status_code == 302
    changed = client.post("/account/password", data={
        **get_form(), "new_password": "long-new-password-789",
        "confirm_password": "long-new-password-789",
    })
    assert changed.status_code == 302
    assert changed.headers["Location"].endswith("/login")
    assert client.get("/account").status_code == 302
    with Session(client.application.extensions["ema_engine"]) as db:
        user = db.get(User, owner_id)
        assert not check_password_hash(user.password_hash, "secure-password-c")
        assert check_password_hash(user.password_hash, "long-new-password-789")
    denied = client.post("/login", data={
        "csrf_token": csrf(client), "email": "owner@example.cz",
        "password": "secure-password-c"
    })
    assert denied.status_code == 200
    accepted = client.post("/login", data={
        "csrf_token": csrf(client), "email": "owner@example.cz",
        "password": "long-new-password-789"
    })
    assert accepted.status_code == 302


def test_ai_sees_bounded_screen_hint_without_extra_permissions(web_client, monkeypatch):
    client = web_client
    login(client, "owner")
    app = client.application
    app.config.update(EMA_AI_ENGINE_API_KEY="test-legacy-key",
                      EMA_AI_ALLOWED_EMAILS="owner@example.cz")
    seen = []
    monkeypatch.setattr("ema.web.run_assistant",
                        lambda **kwargs: (seen.append(kwargs) or "Mohu tě provést touto stránkou."))
    response = client.post("/assistant/threads", data={"csrf_token": csrf(client)})
    assert response.status_code == 201
    tid = response.get_json()["id"]
    for index, context in enumerate(["mail_hub", "secret_org_admin"]):
        response = client.post("/assistant/api/message", data={
            "csrf_token": csrf(client), "thread_id": str(tid),
            "body": "Co zde mohu udělat?", "page_context": context,
            "nonce": "context-screen-test-" + str(index).zfill(5) + "-ABCDEF",
        })
        assert response.status_code == 200
    assert seen[0]["page_context"] == "mail_hub"
    assert seen[1]["page_context"] == "unknown"
    assert seen[0]["project_id"] is None
    assert seen[0]["selected_project"] is None


def test_password_visibility_is_only_local_dom_behavior(web_client):
    client = web_client
    page = client.get("/login")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'id="ema-login-password"' in html
    assert 'data-ema-password-toggle' in html
    assert 'autocomplete="current-password"' in html
    code = (ROOT / "static" / "ema-account-login-v1.js").read_text()
    assert 'field.type = shown ? "text" : "password"' in code
    assert 'aria-pressed' in code
    assert "fetch(" not in code


def test_ema_password_minimum_is_exactly_11_characters(web_client):
    """Client/browser and server agree: 10 rejected, 11 accepted, no silent fallback."""
    client = web_client
    login(client, "owner")
    owner_id = client.application.ids["owner"]
    account = client.get("/account").get_data(as_text=True)
    assert 'name="new_password" minlength="11"' in account
    assert 'name="confirm_password" minlength="11"' in account
    assert "Minimálně 11 znaků." in account

    too_short = "Heslo1234!"  # 10 characters
    allowed = "Heslo12345!"  # 11 characters
    assert len(too_short) == 10 and len(allowed) == 11

    rejected = client.post("/account/password", data={
        "csrf_token": csrf(client), "current_password": "secure-password-c",
        "new_password": too_short, "confirm_password": too_short,
    }, follow_redirects=True)
    assert rejected.status_code == 200
    assert "11–128 znaků" in rejected.get_data(as_text=True)
    with Session(client.application.extensions["ema_engine"]) as db:
        assert check_password_hash(db.get(User, owner_id).password_hash, "secure-password-c")

    changed = client.post("/account/password", data={
        "csrf_token": csrf(client), "current_password": "secure-password-c",
        "new_password": allowed, "confirm_password": allowed,
    })
    assert changed.status_code == 302
    assert changed.headers["Location"].endswith("/login")
    assert client.get("/account").status_code == 302
    with Session(client.application.extensions["ema_engine"]) as db:
        assert check_password_hash(db.get(User, owner_id).password_hash, allowed)


def test_superadmin_temporary_password_minimum_is_also_11(web_client):
    client = web_client
    login(client, "admin")
    page = client.get("/superadmin").get_data(as_text=True)
    assert 'required minlength="11"' in page
    assert "Dočasné heslo (min. 11 znaků)" in page

    too_short = client.post("/superadmin/users", data={
        "csrf_token": csrf(client), "name": "Short", "email": "short@example.cz",
        "password": "Heslo1234!",
    })
    assert too_short.status_code == 400
    accepted = client.post("/superadmin/users", data={
        "csrf_token": csrf(client), "name": "Eleven", "email": "eleven@example.cz",
        "password": "Heslo12345!",
    })
    assert accepted.status_code == 302
    with Session(client.application.extensions["ema_engine"]) as db:
        new_user = db.query(User).filter(User.email == "eleven@example.cz").one()
        assert check_password_hash(new_user.password_hash, "Heslo12345!")
