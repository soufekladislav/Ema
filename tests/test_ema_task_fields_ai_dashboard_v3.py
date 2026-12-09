"""EMA 2026-12-01: inline task fields, cross-company transfer and real AI task context."""
import json
from datetime import datetime
from types import SimpleNamespace
from sqlalchemy import select
from sqlalchemy.orm import Session
from ema.models import Membership, Task, ProjectGrant
from tests.test_navigation import web_client, login, csrf


def _task_id(client, title="Assigned project task"):
    with Session(client.application.extensions["ema_engine"]) as db:
        return db.scalar(select(Task).where(Task.title == title)).id


def test_task_field_editor_shows_all_fields_and_updates_only_selected_value(web_client):
    client = web_client
    login(client, "owner")
    tid = _task_id(client)
    html = client.get("/tasks").get_data(as_text=True)
    for name in ("title", "description", "organization_id", "project_id", "due"):
        assert f'data-task-field="{name}"' in html
        assert f'name="field" value="{name}"' in html
    assert "Upravit úkol – Firma" in html
    assert "Upravit úkol – Popis" in html
    edited = client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "description",
        "value": "Přehledný popis přímo v detailu.",
    })
    assert edited.status_code == 302
    assert f"task={tid}" in edited.headers["Location"]
    with Session(client.application.extensions["ema_engine"]) as db:
        task = db.get(Task, tid)
        assert task.description == "Přehledný popis přímo v detailu."
        assert task.title == "Assigned project task"
        assert task.project_id == client.application.ids["project"]
    assert client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "due", "value": "2026-13-41",
    }).status_code == 400
    assert client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "status", "value": "approved",
    }).status_code == 400


def test_task_can_move_between_own_firms_and_then_choose_new_project(web_client):
    client = web_client
    engine = client.application.extensions["ema_engine"]
    ids = client.application.ids
    with Session(engine) as db:
        db.add(Membership(user_id=ids["owner"], organization_id=ids["secret_org"], role="owner"))
        db.commit()
    login(client, "owner")
    tid = _task_id(client)
    move = client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "organization_id",
        "value": str(ids["secret_org"]),
    })
    assert move.status_code == 302
    with Session(engine) as db:
        task = db.get(Task, tid)
        assert task.organization_id == ids["secret_org"]
        assert task.project_id is None  # do not leave a cross-tenant project link
        assert task.title == "Assigned project task"
    detail = client.get("/tasks").get_data(as_text=True)
    assert "Fresh Develop" in detail
    assign = client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "project_id",
        "value": str(ids["secret_project"]),
    })
    assert assign.status_code == 302
    with Session(engine) as db:
        task = db.get(Task, tid)
        assert task.project_id == ids["secret_project"]
    # A project from the old company no longer fits the new company.
    assert client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "project_id",
        "value": str(ids["project"]),
    }).status_code == 400


def test_task_cross_company_transfer_denied_without_both_write_grants(web_client):
    client = web_client
    ids = client.application.ids
    login(client, "owner")
    tid = _task_id(client)
    denied = client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "organization_id",
        "value": str(ids["secret_org"]),
    })
    assert denied.status_code == 403
    with Session(client.application.extensions["ema_engine"]) as db:
        assert db.get(Task, tid).organization_id == ids["org"]
    # Project-only viewer cannot edit a company task, even in a visible project.
    client.post("/logout", data={"csrf_token": csrf(client)})
    login(client, "guest")
    assert client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "organization_id",
        "value": str(ids["org"]),
    }).status_code == 403


def test_project_editor_without_company_membership_cannot_move_company(web_client):
    client = web_client
    ids = client.application.ids
    with Session(client.application.extensions["ema_engine"]) as db:
        grant = db.scalar(select(ProjectGrant).where(
            ProjectGrant.project_id == ids["project"],
            ProjectGrant.user_id == ids["guest"]))
        grant.role = "editor"
        db.commit()
    login(client, "guest")
    tid = _task_id(client)
    html = client.get("/tasks").get_data(as_text=True)
    assert 'data-task-field="organization_id"' in html  # visible as read-only
    assert 'name="field" value="organization_id"' not in html  # no change form
    assert client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "title", "value": "Nový název",
    }).status_code == 302
    assert client.post(f"/tasks/{tid}/field", data={
        "csrf_token": csrf(client), "field": "organization_id",
        "value": str(ids["org"]),
    }).status_code == 403


def test_dashboard_has_quick_task_links_pencil_and_one_click_completion(web_client):
    client = web_client
    login(client, "owner")
    tid = _task_id(client)
    page = client.get("/").get_data(as_text=True)
    assert f"/tasks?task={tid}" in page
    assert "Upravit úkol:" in page
    assert f"/tasks/{tid}/toggle" in page
    assert 'name="return_dashboard" value="1"' in page
    response = client.post(f"/tasks/{tid}/toggle", data={
        "csrf_token": csrf(client), "return_dashboard": "1",
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")
    with Session(client.application.extensions["ema_engine"]) as db:
        assert db.get(Task, tid).done is True
    client.post("/logout", data={"csrf_token": csrf(client)})
    login(client, "guest")
    guest_page = client.get("/").get_data(as_text=True)
    assert "Company-only secret task" not in guest_page
    assert "Other company task" not in guest_page


def test_central_snapshot_receives_real_tasks_from_dashboard(web_client):
    from ema.fresh_integration import snapshot
    app=web_client.application
    with Session(app.extensions["ema_engine"]) as db:
        data,revision=snapshot(db,app.ids["owner"],None,None)
        titles={t["title"] for t in data["open_tasks"]}
        assert "Assigned project task" in titles
        assert "Company-only secret task" in titles
        assert "Other company task" not in titles
        assert data["open_tasks_count"]>=2
        guest,_=snapshot(db,app.ids["guest"],None,None)
        assert "Company-only secret task" not in {t["title"] for t in guest["open_tasks"]}
