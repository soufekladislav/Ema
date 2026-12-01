"""Compact task rows: accurate Czech calendar urgency, expansion and tenant scoping."""
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ema.models import Task
from tests.test_navigation import web_client, login, csrf


def _task_row(html, title):
    # The summary title occurs before any nested edit <details>.
    # Splitting at the outer task marker keeps each urgency class local.
    for section in html.split('<details name="ema-task-rows"')[1:]:
        if title in section.split("</summary>", 1)[0]:
            return section
    raise AssertionError(f"Task row not found: {title}")


def test_tasks_are_compact_until_open_and_today_overdue_are_prioritized(web_client, monkeypatch):
    monkeypatch.setattr("ema.web.prague_today", lambda: date(2026, 11, 30))
    client = web_client
    org = client.application.ids["org"]
    pid = client.application.ids["project"]
    with Session(client.application.extensions["ema_engine"]) as db:
        # Keep the existing fixture task out of today's urgency counts.
        fixture_task = db.scalar(select(Task).where(Task.title == "Assigned project task"))
        fixture_task.due_at = datetime(2026, 12, 1)
        db.add_all([
            Task(organization_id=org, project_id=pid, title="Today task",
                 description="Text only in expanded detail", due_at=datetime(2026, 11, 30)),
            Task(organization_id=org, project_id=pid, title="Late task",
                 due_at=datetime(2026, 11, 28)),
            Task(organization_id=org, project_id=pid, title="Done late task",
                 done=True, due_at=datetime(2026, 11, 20)),
            Task(organization_id=org, title="No deadline task"),
        ])
        db.commit()
    login(client, "owner")
    response = client.get("/tasks")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'Dnes: 1' in html
    assert 'Po termínu: 1' in html
    assert 'name="ema-task-rows"' in html
    assert 'Text only in expanded detail' in html
    assert "Text only in expanded detail" not in _task_row(html, "Today task").split("</summary>", 1)[0]

    today = _task_row(html, "Today task")
    assert 'is-today' in today.split(">", 1)[0]
    assert 'data-task-urgency="today"' in today.split(">", 1)[0]
    assert 'Dnes' in today.split("</summary>", 1)[0]
    assert 'ema-task-detail-fields' in today
    assert 'data-task-field="description"' in today
    assert 'data-task-field="organization_id"' in today
    assert 'Upravit úkol' in today
    assert 'Dokončit úkol' in today

    late = _task_row(html, "Late task")
    assert 'is-overdue' in late.split(">", 1)[0]
    assert 'Po termínu' in late.split("</summary>", 1)[0]

    done = _task_row(html, "Done late task")
    assert 'is-done' in done.split(">", 1)[0]
    assert 'is-overdue' not in done.split(">", 1)[0]
    assert 'data-task-urgency="done"' in done.split(">", 1)[0]
    assert 'Dokončeno' in done.split("</summary>", 1)[0]

    no_date = _task_row(html, "No deadline task")
    assert 'data-task-urgency="normal"' in no_date.split(">", 1)[0]
    assert 'Bez termínu' in no_date.split("</summary>", 1)[0]

    # Reuse the same row template within the existing project workspace.
    detail = client.get(f"/project/{pid}").get_data(as_text=True)
    assert 'name="ema-task-rows"' in detail
    assert 'is-today' in _task_row(detail, "Today task").split(">", 1)[0]
    assert "Text only in expanded detail" in _task_row(detail, "Today task")
    assert "No deadline task" not in detail


def test_project_viewer_gets_expandable_details_without_write_actions(web_client, monkeypatch):
    monkeypatch.setattr("ema.web.prague_today", lambda: date(2026, 11, 30))
    client = web_client
    pid = client.application.ids["project"]
    other = client.application.ids["secret_project"]
    login(client, "guest")
    html = client.get("/tasks").get_data(as_text=True)
    assert 'name="ema-task-rows"' in html
    assert "Assigned project task" in html
    assert 'Upravit úkol' not in html
    assert 'Dokončit úkol' not in html
    assert 'Company-only secret task' not in html
    assert 'Other company task' not in html
    detail = client.get(f"/project/{pid}").get_data(as_text=True)
    assert 'name="ema-task-rows"' in detail
    assert 'Upravit úkol' not in detail
    assert client.get(f"/project/{other}").status_code == 403
