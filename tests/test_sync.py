"""Pruebas con un Canvas y un Notion simulados en memoria (sin red ni tokens)."""

import os
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import requests

os.environ.update(
    CANVAS_DOMAIN="canvas.test", CANVAS_TOKEN="x", NOTION_TOKEN="x", NOTION_DATABASE_ID="main",
    ALERTS_DATABASE_ID="alerts", TIMEZONE="America/El_Salvador",
)
os.environ.pop("SYNC_STATUS_DATABASE_ID", None)
os.environ.pop("OPENROUTER_API_KEY", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import alerts  # noqa: E402
import reports  # noqa: E402
import sync  # noqa: E402
from alerts import due_soon_alert, token_expiry_alert  # noqa: E402

NOW = datetime.now(timezone.utc)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeNotion:
    def __init__(self):
        self.pages_by_id = {}
        self.blocks_by_page = {}
        self.count = 0
        self.databases = SimpleNamespace(retrieve=lambda database_id: {"data_sources": [{"id": database_id}]})
        self.data_sources = SimpleNamespace(
            retrieve=lambda data_source_id: {"properties": {}}, update=lambda **kw: None, query=self.query
        )
        self.pages = SimpleNamespace(create=self.create, update=self.update)
        self.blocks = SimpleNamespace(
            children=SimpleNamespace(
                list=lambda block_id, page_size: {"results": list(self.blocks_by_page.get(block_id, []))},
                append=self.append,
            ),
            delete=self.delete_block,
        )

    def new_id(self):
        self.count += 1
        return f"id{self.count}"

    def create(self, parent, properties, children=()):
        page = {
            "id": self.new_id(), "source": parent["data_source_id"], "properties": dict(properties),
        }
        self.pages_by_id[page["id"]] = page
        return page

    def update(self, page_id, properties):
        self.pages_by_id[page_id]["properties"].update(properties)

    def query(self, data_source_id, filter, **kwargs):
        pages = [p for p in self.pages_by_id.values() if p["source"] == data_source_id]
        wanted = (filter.get("rich_text") or filter.get("title"))["equals"]
        results = [p for p in pages if self.value(p, filter["property"]) == wanted]
        return {"results": results, "has_more": False}

    def append(self, block_id, children, position):
        blocks = self.blocks_by_page.setdefault(block_id, [])
        added = [{**child, "id": self.new_id()} for child in children]
        ids = [b["id"] for b in blocks]
        at = ids.index(position["after_block"]["id"]) + 1 if position["type"] == "after_block" else 0
        blocks[at:at] = added
        return {"results": added}

    def delete_block(self, block_id):
        for blocks in self.blocks_by_page.values():
            blocks[:] = [b for b in blocks if b["id"] != block_id]

    @staticmethod
    def value(page, name):
        return sync.property_value(page["properties"].get(name))

    def find(self, canvas_id):
        found = self.query("main", {"property": "Canvas ID", "rich_text": {"equals": canvas_id}})["results"]
        assert len(found) <= 1
        return found[0] if found else None

    def alerts(self):
        # Los reportes dependen de la hora en que corre la prueba; se prueban aparte.
        return [
            p for p in self.pages_by_id.values()
            if p["source"] == "alerts" and self.value(p, "Tipo") in ("Entregas", "Error", "Token", "Sin fecha")
        ]

    def reports(self):
        return [p for p in self.pages_by_id.values() if p["source"] == "alerts" and p not in self.alerts()]


class World:
    """Estado de Canvas que cada prueba va cambiando entre corridas."""

    def __init__(self, monkeypatch):
        self.notion = FakeNotion()
        self.assignment = {
            "id": 1, "course_id": 7, "name": "Tarea", "points_possible": 10, "html_url": "/a/1",
            "submission_types": ["online_upload"], "due_at": iso(NOW + timedelta(days=10)),
            "submission": {"workflow_state": "unsubmitted"},
        }
        self.override = None
        self.announcements = []
        self.file = None
        self.writes = []
        monkeypatch.setattr(sync, "notion", self.notion)
        monkeypatch.setattr(sync, "notion_md", self.notion)
        monkeypatch.setattr(sync, "sync_page_details", lambda *a: False)
        monkeypatch.setattr(sync, "upload_to_notion", lambda *a: "upload")
        monkeypatch.setattr(sync, "canvas_get_paginated", self.get)
        monkeypatch.setattr(sync, "canvas_get_optional", lambda url: self.file)
        monkeypatch.setattr(
            sync, "canvas",
            SimpleNamespace(
                get=lambda *a, **k: SimpleNamespace(content=b"%PDF", raise_for_status=lambda: None),
                put=self.write, post=self.write,
            ),
        )

    def get(self, url, params=None):
        if url.endswith("/courses"):
            return [{"id": 7, "name": "Curso"}]
        if url.endswith("/assignments"):
            return [self.assignment]
        if url.endswith("/planner/overrides"):
            return [self.override] if self.override else []
        if url.endswith("/planner/items"):
            if not self.assignment["due_at"]:
                return []
            return [{
                "plannable_type": "assignment", "plannable_id": 1, "course_id": 7, "context_name": "Curso",
                "html_url": "/a/1", "plannable": {"title": self.assignment["name"]},
                "plannable_date": self.assignment["due_at"], "planner_override": self.override,
            }]
        if url.endswith("/announcements"):
            return self.announcements
        if url.endswith("/modules"):
            return [{"id": 3, "name": "Semana 1"}]
        if url.endswith("/items"):
            return [{"id": 5, "type": "File", "title": "Guía", "url": "https://canvas.test/f"}] if self.file else []
        return []

    def write(self, url, json, **kwargs):
        self.writes.append(json["marked_complete"])
        self.override = {"id": 9, "plannable_type": "assignment", "plannable_id": 1,
                         "marked_complete": json["marked_complete"]}
        return SimpleNamespace(raise_for_status=lambda: None)

    def run(self):
        sync.stats.update(created=0, updated=0, warnings=0)
        sync.run()
        return self.notion.find("assignment-1")

    def value(self, name):
        return self.notion.value(self.notion.find("assignment-1"), name)

    def set_status(self, name):
        self.notion.find("assignment-1")["properties"]["Status"] = {"status": {"name": name}}


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def test_second_run_without_changes_writes_nothing(world):
    world.file = {"id": 1, "content-type": "application/pdf", "url": "u", "modified_at": "a", "size": 1}
    world.run()
    world.run()
    assert (sync.stats["created"], sync.stats["updated"], sync.stats["warnings"]) == (0, 0, 0)
    assert world.writes == []


def test_due_date_changes_and_removal_reach_notion(world):
    world.run()
    new_date = iso(NOW + timedelta(days=20))
    world.assignment["due_at"] = new_date
    world.run()
    assert world.notion.find("assignment-1")["properties"]["Due Date"]["date"]["start"] == new_date
    world.assignment["due_at"] = None
    world.run()
    assert world.value("Due Date") is None


@pytest.mark.parametrize("manual", ["2027-01-10", "2027-01-10T15:00:00-06:00"])
def test_manual_due_date_survives_while_canvas_has_none(world, manual):
    world.assignment["due_at"] = None
    world.run()
    world.notion.find("assignment-1")["properties"]["Due Date"] = {"date": {"start": manual}}
    world.run()
    world.run()
    assert world.notion.find("assignment-1")["properties"]["Due Date"] == {"date": {"start": manual}}
    assert sync.stats["updated"] == 0
    canvas_date = iso(NOW + timedelta(days=5))
    world.assignment["due_at"] = canvas_date  # el profesor pone fecha: manda Canvas
    world.run()
    assert world.notion.find("assignment-1")["properties"]["Due Date"]["date"]["start"] == canvas_date


def test_missing_due_date_alert_once_a_day_until_filled(world, monkeypatch):
    monkeypatch.setattr(alerts, "MISSING_DUE_HOUR", 0)
    world.assignment["due_at"] = None
    world.run()
    world.run()
    (alert,) = world.notion.alerts()
    assert world.notion.value(alert, "Mensaje") == "Curso · Tarea"
    del world.notion.pages_by_id[alert["id"]]  # como si ya fuera otro día
    world.notion.find("assignment-1")["properties"]["Due Date"] = {"date": {"start": "2027-01-10"}}
    world.run()
    assert world.notion.alerts() == []


def test_missing_due_date_alert_waits_for_morning():
    tasks = [("Tarea", "Curso")]
    morning = datetime(2026, 12, 26, 8, tzinfo=ZoneInfo("America/El_Salvador"))
    assert alerts.missing_due_alert(tasks, morning - timedelta(minutes=1)) is None
    assert alerts.missing_due_alert(tasks, morning) == ("Agrega la fecha de entrega · 26/12/2026", "Curso · Tarea")
    assert alerts.missing_due_alert([], morning) is None


def test_undated_assignment_keeps_done_mark(world):
    world.assignment["due_at"] = None
    world.run()
    world.set_status("Done")
    world.run()
    world.run()
    assert world.value("Status") == "Done"
    assert world.writes == [True]


def test_mark_and_unmark_in_notion_reach_canvas(world):
    world.run()
    world.set_status("Done")
    world.run()
    world.set_status("Not started")
    world.run()
    world.run()
    assert world.writes == [True, False]
    assert world.value("Status") == "Not started"


def test_mark_and_unmark_in_canvas_reach_notion(world):
    world.run()
    world.override = {"id": 9, "marked_complete": True}
    world.run()
    assert world.value("Status") == "Done"
    world.override["marked_complete"] = False
    world.run()
    assert world.value("Status") == "Not started"
    assert world.writes == []


def test_unmarking_a_delivered_task_sticks(world):
    world.assignment["submission"] = {"workflow_state": "submitted", "submitted_at": iso(NOW)}
    world.run()
    assert world.value("Status") == "Done"
    world.set_status("In progress")
    world.run()
    world.run()
    assert world.writes == [False]
    assert world.value("Status") == "In progress"


def test_failed_canvas_write_is_retried_next_run(world, monkeypatch):
    world.run()
    world.set_status("Done")

    def fail(*args, **kwargs):
        raise requests.ConnectionError

    ok = sync.canvas.post
    sync.canvas.post = fail
    world.run()
    assert sync.stats["warnings"] == 1 and world.value("Status") == "Done"
    sync.canvas.post = ok
    world.run()
    assert world.writes == [True] and world.value("Status") == "Done"


def test_old_task_is_kept_and_still_gets_its_grade(world):
    world.assignment["due_at"] = iso(NOW - timedelta(days=90))
    world.assignment["submission"] = {"workflow_state": "submitted", "submitted_at": iso(NOW), "late": True}
    assert world.run() and world.value("Entrega") == "Tarde"
    world.assignment["submission"].update(workflow_state="graded", score=9, grade="9")
    assert world.run() and world.value("Entrega") == "Calificado" and world.value("Nota %") == 90


def test_categories(world):
    world.announcements = [{"id": 4, "title": "Aviso", "context_code": "course_7", "posted_at": iso(NOW)}]
    world.file = {"id": 1}
    world.run()
    categories = {
        key: world.notion.value(world.notion.find(key), "Category")
        for key in ("assignment-1", "announcement-4", "module_item-5")
    }
    assert categories == {
        "assignment-1": "Assignment", "announcement-4": "Announcement", "module_item-5": "Module"
    }
    assert sync.type_properties("Quiz")["Category"] == {"select": {"name": "Quiz"}}
    assert sync.type_properties("Course Grade")["Category"] == {"select": None}


@pytest.mark.parametrize("key, flag", [("module_item-5", "Revisado Mod"), ("announcement-4", "Revisado Ann")])
def test_reviewed_flags_belong_to_the_student(world, key, flag):
    assert sync.REQUIRED_PROPERTIES[flag] == {"checkbox": {}}
    world.file = {"id": 1}
    world.announcements = [{"id": 4, "title": "Aviso", "context_code": "course_7", "posted_at": iso(NOW)}]
    world.run()
    page = world.notion.find(key)
    assert flag not in page["properties"]  # Notion la crea desmarcada
    page["properties"][flag] = {"checkbox": True}
    page["properties"]["Name"] = {"title": [{"text": {"content": "Nombre viejo"}}]}
    world.run()  # el nombre cambió, así que el sync sí actualiza la página
    page = world.notion.find(key)
    assert world.notion.value(page, "Name") != "Nombre viejo"
    assert page["properties"][flag] == {"checkbox": True}


def test_select_names_without_commas():
    assert sync.select_value("Semana 1, 2,3") == {"select": {"name": "Semana 1 - 2 - 3"}}


def test_pdf_is_replaced_only_when_it_changes(world):
    world.file = {"id": 1, "content-type": "application/pdf", "url": "u", "modified_at": "a", "size": 1}
    world.run()
    page_id = world.notion.find("module_item-5")["id"]
    blocks = world.notion.blocks_by_page[page_id]
    blocks.append({"id": "mine", "type": "pdf"})  # PDF que agregó el estudiante
    first = blocks[0]["id"]
    world.run()
    assert blocks[0]["id"] == first
    world.file["modified_at"] = "b"
    world.run()
    assert [b["type"] for b in blocks] == ["pdf", "heading_2", "pdf"]
    assert blocks[0]["id"] != first and blocks[-1]["id"] == "mine"
    assert world.notion.value(world.notion.find("module_item-5"), "Módulo") == "Semana 1"


def test_alert_every_run_until_delivered(world):
    world.assignment["due_at"] = iso(NOW + timedelta(minutes=1))
    world.run()
    world.run()
    assert len(world.notion.alerts()) == 2
    world.assignment["submission"] = {"workflow_state": "submitted", "submitted_at": iso(NOW)}
    world.run()
    assert len(world.notion.alerts()) == 2


def test_alert_uses_local_day():
    now = datetime(2026, 12, 25, 20, tzinfo=ZoneInfo("America/El_Salvador"))
    tasks = [
        ("Hoy", "C", "2026-12-26T05:59:59Z"),  # 23:59 del 25 en El Salvador
        ("Mañana", "C", "2026-12-27T05:59:59Z"),
        ("Pasado", "C", "2026-12-28T05:59:59Z"),
        ("Ayer", "C", "2026-12-25T05:59:59Z"),
        ("Sin fecha", "C", None),
    ]
    tasks = [(name, course, reports.parse_date(due)) for name, course, due in tasks]
    title, message = due_soon_alert(tasks, now)
    assert title == "Hoy: Hoy · Mañana: Mañana"
    assert message.splitlines() == ["Hoy 23:59 · C · Hoy", "Mañana 23:59 · C · Mañana"]
    assert due_soon_alert(tasks[2:], now) is None


def test_token_reminder_is_sent_once_from_a_week_before(world, monkeypatch):
    today = datetime.now(ZoneInfo("America/El_Salvador")).date()
    monkeypatch.setattr(sync, "CANVAS_TOKEN_EXPIRES", str(today + timedelta(days=8)))
    world.run()
    assert world.notion.alerts() == []
    monkeypatch.setattr(sync, "CANVAS_TOKEN_EXPIRES", str(today + timedelta(days=7)))
    world.run()
    world.run()
    assert len(world.notion.alerts()) == 1
    monkeypatch.setattr(sync, "CANVAS_TOKEN_EXPIRES", "25/03/2027")
    world.run()
    assert sync.stats["warnings"] == 1 and len(world.notion.alerts()) == 1


def test_token_reminder_repeats_a_week_before_each_expiry():
    day, expiry, seen, renewals = date(2026, 12, 25), date(2027, 3, 25), set(), []
    for _ in range(3 * 365):
        alert = token_expiry_alert("2027-03-25", day, "ana/copia")
        if alert and alert[0] not in seen:  # el estudiante renueva por 90 días al recibirlo
            seen.add(alert[0])
            assert (expiry - day).days == 7
            expiry = day + timedelta(days=90)
            assert f"Expiration date: {expiry:%B} {expiry.day}, {expiry.year}" in alert[0]
            assert alert[0].split(" · ")[1] in alert[1].splitlines()
            assert alert[1].endswith("-R ana/copia")
            renewals.append(day)
        day += timedelta(days=1)
    assert renewals[:3] == [date(2027, 3, 18), date(2027, 6, 9), date(2027, 8, 31)]
    assert len(renewals) == 13


def test_expired_canvas_token_sends_error_alert(world, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    def unauthorized(*args, **kwargs):
        raise requests.HTTPError(response=SimpleNamespace(status_code=401))

    monkeypatch.setattr(sync, "canvas_get_paginated", unauthorized)
    with pytest.raises(requests.HTTPError):
        sync.main()
    (alert,) = world.notion.alerts()
    assert "token de Canvas" in world.notion.value(alert, "Mensaje")


def test_canvas_requests_retry_temporary_errors():
    codes = [503, 500, 200]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(codes.pop(0))
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    session = sync.canvas_session()
    session.mount("http://", session.get_adapter("https://"))
    try:
        assert session.get(f"http://127.0.0.1:{server.server_port}", timeout=5).status_code == 200
    finally:
        server.shutdown()
    assert codes == []


SV = ZoneInfo("America/El_Salvador")
SUNDAY = datetime(2026, 12, 27, 20, 1, tzinfo=SV)


def sample_tasks():
    def at(day, hour=12):
        return datetime(2026, 12, day, hour, tzinfo=SV)

    return [
        reports.Task("Ensayo", "Física", True, "Calificado", due=at(26), created=at(20), completed=at(24),
                     graded=at(26, 15), score=9, points=10),
        reports.Task("Lab", "Física", True, "Tarde", due=at(23), created=at(22), completed=at(24)),
        reports.Task("Guía", "Mate", False, "Sin entregar", due=at(26)),
        reports.Task("Proyecto", "Mate", False, "Sin entregar", due=at(30)),
        reports.Task("Vieja", "Mate", True, "Entregado", due=at(16), created=at(10), completed=at(15)),
    ]


def test_weekly_numbers():
    start, end = reports.weekly_period(SUNDAY)
    numbers, detail = reports.weekly_facts(sample_tasks(), [("Física", 91.25)], start, end)
    assert numbers.splitlines() == [
        "Completaste 2 (1 tarde); la semana anterior, 1.",
        "Vencieron sin hacer: 1.",
        "Te calificaron 1, promedio 90%.",
        "De creada a completada: 3 días en promedio (de 2 a 4).",
        "Las que hiciste a tiempo quedaron 2 días antes del límite, en promedio.",
        "Próximos 7 días: 1 pendientes.",
    ]
    assert "Física · Ensayo: 9/10 (90%)" in detail and "Física · Lab · 2 días · tarde" in detail


def test_weekly_period_boundaries():
    assert reports.weekly_period(SUNDAY - timedelta(minutes=2)) is None
    assert reports.weekly_period(SUNDAY) == reports.weekly_period(SUNDAY + timedelta(hours=20))
    assert reports.weekly_period(SUNDAY + timedelta(hours=24)) is None


def test_daily_facts():
    announcements = [
        {"title": "Parcial", "course": "Mate", "message": "<p>El <b>parcial</b> es el 30</p>", "posted_at": "2026-12-24T18:00:00Z"},
        {"title": "Viejo", "message": "x", "posted_at": "2026-12-01T18:00:00Z"},
    ]
    facts = reports.daily_facts(sample_tasks(), announcements, SUNDAY.replace(hour=8))
    assert "Física · Ensayo: hecha" in facts and "Mate · Guía: SIN HACER" in facts
    assert "30/12 12:00 · Mate · Proyecto" in facts
    assert "24/12 · Mate · Parcial: El parcial es el 30" in facts and "Viejo" not in facts
    assert reports.daily_facts([], [], SUNDAY) is None
    assert reports.daily_title(SUNDAY.replace(hour=4)) is None


def test_reports_are_sent_once_and_survive_qwen_failure(world, monkeypatch):
    calls = []

    def chat(key, model, system, user):
        calls.append(system)
        if system == reports.WEEKLY_PROMPT:
            raise RuntimeError("HTTP 402")
        return "Hola"

    monkeypatch.setattr(sync, "OPENROUTER_API_KEY", "x")
    monkeypatch.setattr(sync.llm, "chat", chat)
    for _ in range(2):
        sync.send_reports(sample_tasks(), [], [], SUNDAY)
    daily, weekly = world.notion.reports()
    assert len(calls) == 2
    assert world.notion.value(daily, "Mensaje") == "Hola"
    assert world.notion.value(weekly, "Mensaje").startswith("Completaste 2")


def test_completion_dates(world):
    world.assignment["created_at"] = iso(NOW - timedelta(days=3))
    world.run()
    world.set_status("Done")
    world.run()
    marked = world.value("Completed At")
    assert marked is not None and world.value("Created At") is not None
    world.run()
    assert world.value("Completed At") == marked and sync.stats["updated"] == 0
    world.set_status("Not started")
    world.run()
    assert world.value("Completed At") is None
    submitted = iso(NOW - timedelta(hours=5))
    world.assignment["submission"] = {
        "workflow_state": "graded", "submitted_at": submitted, "graded_at": iso(NOW), "score": 8
    }
    world.run()
    assert world.value("Completed At") == sync.property_value({"date": {"start": submitted}})
    assert world.value("Graded At") is not None and world.value("Status") == "Done"
