"""EMA task editing and the project-first workspace (tenant-safe)."""
from sqlalchemy import select, inspect, text
from sqlalchemy.orm import Session

from ema.models import Base, Project, ProjectGrant, Task, make_session
from ema.schema_upgrade import upgrade_schema
from tests.test_navigation import web_client, login, csrf


def test_project_hub_and_detail_show_assigned_tasks_and_editing(web_client):
    client = web_client
    login(client, "owner")
    org = client.application.ids["org"]
    pid = client.application.ids["project"]
    engine = client.application.extensions["ema_engine"]
    project_page = client.get("/projects")
    assert project_page.status_code == 200
    assert b"Otev\xc5\x99\xc3\xadt projekt" in project_page.data
    assert "Assigned project task".encode() in client.get(f"/project/{pid}").data
    assert b'name="description"' in client.get("/tasks").data

    response = client.post("/tasks", data={
        "csrf_token": csrf(client), "organization_id": str(org),
        "project_id": str(pid), "return_project": str(pid),
        "title": "Nová příprava nabídky",
        "description": "Sepsat rozsah a cenu.\nZavolat klientovi.",
        "due": "2026-12-05",
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/project/{pid}")
    with Session(engine) as db:
        task = db.scalar(select(Task).where(Task.title == "Nová příprava nabídky"))
        assert task.description == "Sepsat rozsah a cenu.\nZavolat klientovi."
        assert task.project_id == pid
        tid = task.id
    overview = client.get("/projects").get_data(as_text=True)
    assert "Otevřít projekt" in overview
    assert "otevřených úkolů" in overview
    detail = client.get(f"/project/{pid}").get_data(as_text=True)
    assert "Sepsat rozsah a cenu." in detail
    assert f"/tasks/{tid}/field" in detail
    assert "Chat s Emou nad projektem" in detail

    response = client.post(f"/tasks/{tid}/edit", data={
        "csrf_token": csrf(client), "return_project": str(pid),
        "title": "Upravená nabídka", "description": "Nové podklady.",
        "due": "2026-12-07", "project_id": str(pid),
    })
    assert response.status_code == 302
    with Session(engine) as db:
        task = db.get(Task, tid)
        assert task.title == "Upravená nabídka"
        assert task.description == "Nové podklady."
        assert task.due_at.strftime("%Y-%m-%d") == "2026-12-07"
    assert "Upravená nabídka" in client.get("/tasks").get_data(as_text=True)

    assert client.post(f"/tasks/{tid}/toggle", data={
        "csrf_token": csrf(client), "return_project": str(pid),
    }).status_code == 302
    assert "Dokončeno" in client.get(f"/project/{pid}").get_data(as_text=True)


def test_project_only_viewer_cannot_edit_or_create_tasks(web_client):
    client = web_client
    login(client, "guest")
    pid = client.application.ids["project"]
    org = client.application.ids["org"]
    other = client.application.ids["secret_project"]
    task_id = 1
    page = client.get(f"/project/{pid}")
    assert page.status_code == 200
    assert b"Assigned project task" in page.data
    assert b"Nov\xc3\xbd \xc3\xbakol v projektu" not in page.data
    assert client.get(f"/project/{other}").status_code == 403
    assert client.post(f"/tasks/{task_id}/edit", data={
        "csrf_token": csrf(client), "title": "Nepovolená změna",
        "project_id": str(pid), "description": "Tajný text"
    }).status_code == 403
    assert client.post("/tasks", data={
        "csrf_token": csrf(client), "organization_id": str(org),
        "project_id": str(pid), "title": "Nepovolený nový"
    }).status_code == 403
    assert client.post(f"/project/{pid}/edit", data={
        "csrf_token": csrf(client), "name": "Zakázaná editace"
    }).status_code == 403


def test_project_editor_can_edit_own_task_but_cannot_unassign_or_cross_tenants(web_client):
    client = web_client
    pid = client.application.ids["project"]
    org = client.application.ids["org"]
    other = client.application.ids["secret_project"]
    engine = client.application.extensions["ema_engine"]
    with Session(engine) as db:
        grant = db.scalar(select(ProjectGrant).where(
            ProjectGrant.project_id == pid,
            ProjectGrant.user_id == client.application.ids["guest"]))
        grant.role = "editor"
        db.commit()
    login(client, "guest")
    response = client.post("/tasks", data={
        "csrf_token": csrf(client), "organization_id": str(org),
        "project_id": str(pid), "title": "Projektový úkol editora",
        "description": "Sdílený v projektu",
    })
    assert response.status_code == 302
    with Session(engine) as db:
        row = db.scalar(select(Task).where(Task.title == "Projektový úkol editora"))
        assert row
        task_id = row.id
    response = client.post(f"/tasks/{task_id}/edit", data={
        "csrf_token": csrf(client), "title": "Úkol po úpravě",
        "description": "Bez přístupu k firmě", "project_id": str(pid),
        "due": "",
    })
    assert response.status_code == 302
    assert client.post(f"/tasks/{task_id}/edit", data={
        "csrf_token": csrf(client), "title": "Odebrat projekt",
        "description": "", "project_id": "",
    }).status_code == 403
    assert client.post(f"/tasks/{task_id}/edit", data={
        "csrf_token": csrf(client), "title": "Cizí projekt",
        "description": "", "project_id": str(other),
    }).status_code == 403
    assert client.post(f"/tasks/{task_id}/edit", data={
        "csrf_token": csrf(client), "title": "Nesmysl",
        "description": "", "project_id": "none",
    }).status_code == 400
    with Session(engine) as db:
        row = db.get(Task, task_id)
        assert row.project_id == pid
        assert row.title == "Úkol po úpravě"


def test_project_detail_edit_and_cross_org_task_rejected(web_client):
    client = web_client
    login(client, "owner")
    pid = client.application.ids["project"]
    other = client.application.ids["secret_project"]
    engine = client.application.extensions["ema_engine"]
    assert client.post(f"/project/{pid}/edit", data={
        "csrf_token": csrf(client),
        "name": "Projekt upravený", "description": "Obchodní zadání",
        "kind": "campaign",
    }).status_code == 302
    assert "Obchodní zadání" in client.get(f"/project/{pid}").get_data(as_text=True)
    with Session(engine) as db:
        p = db.get(Project, pid)
        assert p.name == "Projekt upravený"
        assert p.kind == "campaign"
    assert client.post("/tasks/1/edit", data={
        "csrf_token": csrf(client), "title": "Nesmí změnit firmu",
        "description": "Neprojde", "project_id": str(other),
    }).status_code == 403
    assert client.post(f"/project/{pid}/edit", data={
        "csrf_token": csrf(client), "name": "Neplatný druh",
        "kind": "external",
    }).status_code == 400


def test_task_description_migration_preserves_existing_tasks_and_is_idempotent(tmp_path):
    db_url = "sqlite:///" + str(tmp_path / "old-tasks.sqlite")
    engine, session_factory = make_session(db_url)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        row = Task(organization_id=1, title="Historický úkol", project_id=1, done=True)
        db.add(row)
        db.commit()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE tasks DROP COLUMN description"))
    assert "description" not in {c["name"] for c in inspect(engine).get_columns("tasks")}
    applied = upgrade_schema(engine)
    assert "tasks.description" in applied
    assert "tasks.description" not in upgrade_schema(engine)
    with Session(engine) as db:
        row = db.scalar(select(Task).where(Task.title == "Historický úkol"))
        assert row.description == ""
        assert row.project_id == 1
        assert row.done is True
