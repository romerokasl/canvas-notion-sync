import hashlib
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import requests
from notion_client import APIResponseError, Client
from notion_client.client import RetryOptions
from notion_client.errors import HTTPResponseError, RequestTimeoutError
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import llm
import reports
import sync_status
from alerts import MAX_TEXT, due_soon_alert, missing_due_alert, shorten, token_expiry_alert
from notion_markdown import escape_text, html_to_notion_markdown

CANVAS_DOMAIN = os.environ["CANVAS_DOMAIN"]  # ej. tuescuela.instructure.com
CANVAS_TOKEN = os.environ["CANVAS_TOKEN"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_DATABASE_ID = os.environ["NOTION_DATABASE_ID"]

# Cuántos días atrás de anuncios traer en cada corrida. Los anuncios no
# cambian una vez posteados, así que no hace falta mirar más atrás de esto.
ANNOUNCEMENTS_LOOKBACK_DAYS = int(os.environ.get("ANNOUNCEMENTS_LOOKBACK_DAYS") or "30")

# Zona horaria para mostrar fechas dentro del contenido de cada página
# (ej. "America/El_Salvador"). Las propiedades de fecha no dependen de esto.
TIMEZONE = os.environ.get("TIMEZONE") or "UTC"

# Base donde se escriben las alertas de entregas (ver alerts.py). Sin esta
# variable no se mandan alertas.
ALERTS_DATABASE_ID = os.environ.get("ALERTS_DATABASE_ID")

# Fecha (AAAA-MM-DD) en que vence el primer CANVAS_TOKEN. Desde ahí el aviso para
# renovarlo se repite solo (ver alerts.py).
CANVAS_TOKEN_EXPIRES = os.environ.get("CANVAS_TOKEN_EXPIRES")

# Qwen redacta el resumen diario y el semanal. Sin la llave se mandan solo los datos.
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL") or "qwen/qwen3.7-flash"

CANVAS_HEADERS = {"Authorization": f"Bearer {CANVAS_TOKEN}"}

# Segundos para conectar y para esperar respuesta: sin esto, una conexión
# colgada dejaría la corrida esperando para siempre.
CANVAS_TIMEOUT = (10, 60)


def canvas_session():
    # Reintenta fallos de red y errores temporales de Canvas (4 veces, con espera
    # creciente). Los POST solo se reintentan si no llegaron a conectar, para no
    # crear nada dos veces.
    retry = Retry(
        total=4,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


canvas = canvas_session()

# El contenido de cada página tiene una sección que maneja el script (entre
# estos dos encabezados) y el resto queda libre para las notas del estudiante.
# La sección se reescribe solo cuando cambia lo que viene de Canvas, detectado
# con el hash que va en su pie ("ref:...").
DETAILS_HEADING = "## 📌 Detalles de Canvas"
NOTES_HEADING = "## ✍️ Mis notas"
DETAILS_FOOTER = "Se actualiza solo desde Canvas en cada sync; no edites esta sección."
DETAILS_REF = re.compile(r"ref:([0-9a-f]{10})")

SUBMISSION_TYPE_LABELS = {
    "online_upload": "Subir archivo",
    "online_text_entry": "Texto en línea",
    "online_url": "URL",
    "media_recording": "Grabación de audio/video",
    "student_annotation": "Anotación en documento",
    "online_quiz": "Quiz",
    "discussion_topic": "Discusión",
    "external_tool": "Herramienta externa",
    "on_paper": "En papel",
    "none": "Sin entrega en Canvas",
}

SUBMISSION_STATE_LABELS = {
    "unsubmitted": "Sin entregar",
    "submitted": "Entregado",
    "pending_review": "En revisión",
    "graded": "Calificado",
}

# Tipos de item de módulo que son recursos de contenido (material subido por
# el profesor). El resto (Assignment, Quiz, Discussion, SubHeader) ya llega
# por el planner o no tiene contenido propio, así que se ignoran acá.
MODULE_RESOURCE_TYPE_LABELS = {
    "File": "File",
    "Page": "Page",
    "ExternalUrl": "External Url",
    "ExternalTool": "External Tool",
}

# Valores de "Entrega" que significan que el estudiante ya entregó.
DELIVERED_LABELS = ("Entregado", "Tarde", "Calificado")

# Agrupa los valores de "Type" para filtrar y graficar con una sola opción. Lo que
# no está acá (eventos, nota general del curso) queda sin categoría.
CATEGORIES = {
    "Assignment": "Assignment",
    "Sub Assignment": "Assignment",
    "Discussion Topic": "Assignment",
    "Quiz": "Quiz",
    "Announcement": "Announcement",
    "File": "Module",
    "Page": "Module",
    "Wiki Page": "Module",
    "External Url": "Module",
    "External Tool": "Module",
}

# Conteos de la corrida para el reporte de estado. El repo es público y sus
# logs de Actions también, así que se imprimen conteos y nunca nombres.
stats = {"created": 0, "updated": 0, "warnings": 0}


def error_label(error):
    # Solo tipo y código HTTP: el texto de algunos errores trae URLs de descarga
    # de Canvas con tokens (verifier=...) que no deben quedar en logs públicos.
    status = getattr(getattr(error, "response", None), "status_code", None) or getattr(error, "status", None)
    return f"{type(error).__name__} {status}" if status else type(error).__name__


def warn(message, error=None):
    stats["warnings"] += 1
    detail = f" ({error_label(error)})" if error else ""
    print(f"  ⚠️ {message}{detail}")


def count_change(existing, *changes):
    if not existing:
        stats["created"] += 1
    elif any(changes):
        stats["updated"] += 1


# Notion limita la velocidad de las llamadas; con los 2 reintentos por defecto, un
# momento cargado podía tumbar la corrida.
NOTION_RETRY = RetryOptions(max_retries=6)
notion = Client(auth=NOTION_TOKEN, retry=NOTION_RETRY)
# Los endpoints de markdown (/v1/pages/:id/markdown) solo existen desde esta
# versión de la API; el resto del script se queda en la versión por defecto.
notion_md = Client(auth=NOTION_TOKEN, retry=NOTION_RETRY, notion_version="2026-03-11")


def get_data_source_id():
    # Notion's API separates a "database" from its "data source" (a database
    # can have multiple sources). Queries/creates go through the data source.
    database = notion.databases.retrieve(database_id=NOTION_DATABASE_ID)
    return database["data_sources"][0]["id"]


# Propiedades que el script necesita en la base. Si falta alguna (ej. una base
# recién creada que solo tiene "Name"), se crea al inicio de cada corrida; las
# opciones de los selects las va agregando Notion solo a medida que llegan.
REQUIRED_PROPERTIES = {
    "Course": {"select": {}},
    "Type": {"select": {}},
    "Category": {
        "select": {
            "options": [
                {"name": "Assignment", "color": "blue"},
                {"name": "Quiz", "color": "purple"},
                {"name": "Module", "color": "gray"},
                {"name": "Announcement", "color": "red"},
            ]
        }
    },
    "Due Date": {"date": {}},
    "Status": {"status": {}},
    "Canvas Link": {"url": {}},
    "Canvas ID": {"rich_text": {}},
    "Grade": {"rich_text": {}},
    "Puntos": {"number": {}},
    "Nota %": {"number": {}},
    "Entrega": {
        "select": {
            "options": [
                {"name": "Sin entregar", "color": "gray"},
                {"name": "Entregado", "color": "blue"},
                {"name": "Tarde", "color": "orange"},
                {"name": "Calificado", "color": "green"},
                {"name": "Faltante", "color": "red"},
                {"name": "No aplica", "color": "default"},
            ]
        }
    },
    "Módulo": {"select": {}},
    # Las marca el estudiante (recursos de módulos y anuncios); el sync nunca las
    # escribe. Notion las crea desmarcadas, así que lo nuevo llega "sin revisar".
    "Revisado Mod": {"checkbox": {}},
    "Revisado Ann": {"checkbox": {}},
    # Cuándo se creó la tarea en Canvas, cuándo la completaste y cuándo la calificaron.
    "Created At": {"date": {}},
    "Completed At": {"date": {}},
    "Graded At": {"date": {}},
    # Memoria del sync, no son para editar a mano: el último "hecho" acordado
    # entre Notion y Canvas, la última fecha que mandó Canvas (para no borrar la
    # que se puso a mano) y la versión del PDF copiado.
    "Fecha Canvas": {"date": {}},
    "Hecho en Canvas": {"checkbox": {}},
    "PDF Canvas": {"rich_text": {}},
}

TASK_TYPES_FORMULA = (
    '(prop("Type") == "Assignment" or prop("Type") == "Quiz" or prop("Type") == "Discussion Topic")'
)

# Fórmulas: se calculan solas en Notion (gratis y siempre al día), por eso no
# las escribe el script. Van después del resto porque dependen de "Entrega".
FORMULA_PROPERTIES = {
    "Days to Complete": {
        "formula": {"expression": 'dateBetween(prop("Completed At"), prop("Created At"), "days")'}
    },
    "Días restantes": {"formula": {"expression": 'dateBetween(prop("Due Date"), now(), "days")'}},
    "Urgencia": {
        "formula": {
            "expression": (
                f'if(not {TASK_TYPES_FORMULA} or empty(prop("Due Date")) or prop("Status") == "Done"'
                ' or prop("Entrega") == "Entregado" or prop("Entrega") == "Calificado"'
                ' or prop("Entrega") == "Tarde", "",'
                ' if(dateBetween(prop("Due Date"), now(), "hours") < 0, "⚫ Vencida",'
                ' if(dateBetween(prop("Due Date"), now(), "hours") <= 48, "🔴 Alta",'
                ' if(dateBetween(prop("Due Date"), now(), "hours") <= 168, "🟠 Media", "🟢 Baja"))))'
            )
        }
    },
}


def ensure_schema(data_source_id):
    data_source = notion.data_sources.retrieve(data_source_id=data_source_id)
    existing = data_source.get("properties") or {}
    for group in (REQUIRED_PROPERTIES, FORMULA_PROPERTIES):
        missing = {name: config for name, config in group.items() if name not in existing}
        if not missing:
            continue
        try:
            notion.data_sources.update(data_source_id=data_source_id, properties=missing)
            print(f"Propiedades creadas en Notion: {', '.join(missing)}")
        except APIResponseError as error:
            if group is REQUIRED_PROPERTIES:
                raise
            # Una fórmula inválida no debería frenar el sync.
            warn(f"No se pudieron crear las fórmulas {', '.join(missing)}", error)


def canvas_get_paginated(url, params=None):
    items = []
    while url:
        resp = canvas.get(url, headers=CANVAS_HEADERS, params=params, timeout=CANVAS_TIMEOUT)
        resp.raise_for_status()
        items.extend(resp.json())
        # Canvas pagina con un header Link estilo GitHub
        url = resp.links.get("next", {}).get("url")
        params = None
    return items


def fetch_planner_items():
    url = f"https://{CANVAS_DOMAIN}/api/v1/planner/items"
    return canvas_get_paginated(url, {"per_page": 50})


def fetch_undated_items(planner_items, assignments, course_names):
    # El planner no devuelve tareas sin fecha de entrega. Se arman con la misma
    # forma que un item del planner, para que también lleguen a Notion y para que
    # se borre la fecha si el profesor la quita.
    seen = {(item["plannable_type"], item["plannable_id"]) for item in planner_items}
    undated = {}
    for (ptype, pid), assignment in assignments.items():
        # Un quiz o discusión calificada está dos veces en el índice: gana su
        # propio tipo, que es con el que lo identifica el planner.
        if assignment.get("due_at"):
            continue
        if ptype != "assignment" or assignment["id"] not in undated:
            undated[assignment["id"]] = (ptype, pid, assignment)
    undated = [entry for entry in undated.values() if entry[:2] not in seen]
    if not undated:
        return []

    overrides = {
        (override["plannable_type"], override["plannable_id"]): override
        for override in canvas_get_paginated(
            f"https://{CANVAS_DOMAIN}/api/v1/planner/overrides", {"per_page": 50}
        )
    }
    return [
        {
            "plannable_type": ptype,
            "plannable_id": pid,
            "course_id": assignment.get("course_id"),
            "context_name": course_names.get(assignment.get("course_id")),
            "html_url": assignment.get("html_url"),
            "plannable": {"title": assignment.get("name") or "Sin título"},
            "plannable_date": None,
            "planner_override": overrides.get((ptype, pid)),
        }
        for ptype, pid, assignment in undated
    ]


def fetch_active_courses():
    url = f"https://{CANVAS_DOMAIN}/api/v1/courses"
    return canvas_get_paginated(url, {"enrollment_state": "active", "per_page": 50})


def fetch_announcements(course_ids):
    if not course_ids:
        return []
    url = f"https://{CANVAS_DOMAIN}/api/v1/announcements"
    start_date = (
        datetime.now(timezone.utc).date() - timedelta(days=ANNOUNCEMENTS_LOOKBACK_DAYS)
    ).isoformat()
    params = {
        "context_codes[]": [f"course_{course_id}" for course_id in course_ids],
        "start_date": start_date,
        "per_page": 50,
    }
    return canvas_get_paginated(url, params)


def fetch_module_resources(course_ids):
    resources = []
    for course_id in course_ids:
        modules_url = f"https://{CANVAS_DOMAIN}/api/v1/courses/{course_id}/modules"
        modules = canvas_get_paginated(modules_url, {"per_page": 50})
        for module in modules:
            items_url = (
                f"https://{CANVAS_DOMAIN}/api/v1/courses/{course_id}"
                f"/modules/{module['id']}/items"
            )
            items = canvas_get_paginated(items_url, {"per_page": 50})
            for item in items:
                if item.get("type") in MODULE_RESOURCE_TYPE_LABELS:
                    resources.append((course_id, module.get("name") or "", item))
    return resources


def fetch_assignments(course_ids):
    # Todas las tareas de los cursos activos con la propia entrega del
    # estudiante (no requiere acceso de profesor/gradebook). Trae descripción,
    # rúbrica y reglas de entrega para el contenido de la página, y la nota.
    # Se indexan por el tipo/id con el que aparecen en el planner: los quizzes
    # y discusiones calificadas también tienen una tarea asociada.
    index = {}
    for course_id in course_ids:
        url = f"https://{CANVAS_DOMAIN}/api/v1/courses/{course_id}/assignments"
        assignments = canvas_get_paginated(url, {"per_page": 50, "include[]": "submission"})
        for assignment in assignments:
            index[("assignment", assignment["id"])] = assignment
            if assignment.get("quiz_id"):
                index[("quiz", assignment["quiz_id"])] = assignment
            topic = assignment.get("discussion_topic") or {}
            if topic.get("id"):
                index[("discussion_topic", topic["id"])] = assignment
    return index


def canvas_get_optional(url):
    # Para contenido que puede estar bloqueado para el estudiante (módulos aún
    # no liberados, quizzes ocultos): si Canvas lo niega, se sigue sin él.
    resp = canvas.get(url, headers=CANVAS_HEADERS, timeout=CANVAS_TIMEOUT)
    if resp.status_code in (401, 403, 404):
        return None
    resp.raise_for_status()
    return resp.json()


def fetch_course_grades():
    # nota general de cada materia, vía las propias inscripciones del estudiante.
    url = f"https://{CANVAS_DOMAIN}/api/v1/users/self/enrollments"
    params = {"per_page": 50, "state[]": "active", "type[]": "StudentEnrollment"}
    enrollments = canvas_get_paginated(url, params)
    return {enrollment["course_id"]: (enrollment.get("grades") or {}) for enrollment in enrollments}


def format_grade(score, points_possible, letter):
    text = f"{score}/{points_possible}" if points_possible else str(score)
    if letter and str(letter) != str(score):
        text += f" ({letter})"
    return text


def find_existing_page(data_source_id, canvas_id):
    result = notion.data_sources.query(
        data_source_id=data_source_id,
        filter={"property": "Canvas ID", "rich_text": {"equals": str(canvas_id)}},
    )
    return result["results"][0] if result["results"] else None


def property_value(prop):
    # Normaliza una propiedad (tal como la devuelve Notion o como la mandamos)
    # a un valor comparable.
    if not prop:
        return None
    for kind in ("title", "rich_text"):
        if kind in prop:
            return "".join(
                part.get("plain_text") or part.get("text", {}).get("content", "")
                for part in prop[kind] or []
            )
    for kind in ("select", "status"):
        if kind in prop:
            return (prop[kind] or {}).get("name")
    if "date" in prop:
        start = (prop["date"] or {}).get("start")
        if not start:
            return None
        # Notion guarda las fechas al minuto: Canvas manda 05:59:59 y Notion
        # devuelve 05:59:00, así que sin truncar se "actualizaban" en cada corrida.
        return datetime.fromisoformat(start.replace("Z", "+00:00")).replace(second=0, microsecond=0)
    for kind in ("url", "number", "checkbox"):
        if kind in prop:
            return prop[kind]
    return None


def select_value(name):
    # Las opciones de un select de Notion no admiten comas ni más de 100 caracteres.
    name = re.sub(r"\s*,\s*", " - ", name or "").strip()[:100].strip()
    return {"select": {"name": name} if name else None}


def type_properties(type_name):
    return {"Type": select_value(type_name), "Category": select_value(CATEGORIES.get(type_name))}


def update_page(page, properties):
    # Solo escribe lo que cambió. Reescribir todo en cada corrida gasta llamadas
    # a la API y marca cada página como editada cada 4 horas.
    current = page.get("properties", {})
    changed = {
        name: value
        for name, value in properties.items()
        if property_value(value) != property_value(current.get(name))
    }
    if changed:
        notion.pages.update(page_id=page["id"], properties=changed)
    return bool(changed)


def submission_label(assignment):
    submission = assignment.get("submission") or {}
    if submission.get("missing"):
        return "Faltante"
    # Calificado gana sobre el resto: también cuenta lo entregado tarde y lo que
    # se califica sin entrega en Canvas (exámenes en papel, exposiciones).
    if submission.get("workflow_state") == "graded":
        return "Calificado"
    types = set(assignment.get("submission_types") or [])
    if not types or types <= {"none", "on_paper"}:
        return "No aplica"
    if submission.get("submitted_at"):
        return "Tarde" if submission.get("late") else "Entregado"
    return "Sin entregar"


NOTION_SINGLE_PART_LIMIT = 20 * 1024 * 1024
NOTION_PART_SIZE = 10 * 1024 * 1024


def upload_to_notion(filename, content, content_type):
    if len(content) <= NOTION_SINGLE_PART_LIMIT:
        upload = notion.file_uploads.create(
            mode="single_part", filename=filename, content_type=content_type
        )
        notion.file_uploads.send(file_upload_id=upload["id"], file=(filename, content, content_type))
        return upload["id"]

    parts = [content[i : i + NOTION_PART_SIZE] for i in range(0, len(content), NOTION_PART_SIZE)]
    upload = notion.file_uploads.create(
        mode="multi_part", filename=filename, content_type=content_type, number_of_parts=len(parts)
    )
    for number, part in enumerate(parts, start=1):
        notion.file_uploads.send(
            file_upload_id=upload["id"], file=(filename, part, content_type), part_number=str(number)
        )
    notion.file_uploads.complete(file_upload_id=upload["id"])
    return upload["id"]


def pdf_version(file_info):
    # Si el profesor reemplaza el archivo cambia el id, la fecha o el tamaño.
    modified = file_info.get("modified_at") or file_info.get("updated_at")
    return f"{file_info.get('id')}:{modified}:{file_info.get('size')}"


def sync_pdf(page, item):
    # Copia el PDF de Canvas dentro de la página de Notion y lo vuelve a copiar
    # si el profesor lo actualiza. "PDF Canvas" guarda "versión|id del bloque",
    # así solo se reemplaza el bloque que puso el script, nunca otro PDF que haya
    # agregado el estudiante. Devuelve True si copió el PDF.
    page_id = page["id"]
    try:
        file_info = canvas_get_optional(item["url"])
        if not file_info or file_info.get("content-type") != "application/pdf" or not file_info.get("url"):
            return False
        version = pdf_version(file_info)
        stored = property_value(page.get("properties", {}).get("PDF Canvas")) or ""
        stored_version, _, old_block_id = stored.partition("|")
        if stored_version == version:
            return False

        children = notion.blocks.children.list(block_id=page_id, page_size=100)["results"]
        if not stored:
            # PDF copiado antes de que se guardara la versión: se toma como actual.
            existing_pdf = next((block for block in children if block["type"] == "pdf"), None)
            if existing_pdf:
                save_pdf_version(page_id, version, existing_pdf["id"])
                return False

        resp = canvas.get(file_info["url"], headers=CANVAS_HEADERS, timeout=CANVAS_TIMEOUT)
        resp.raise_for_status()
        filename = file_info.get("display_name") or file_info.get("filename") or "archivo.pdf"
        upload_id = upload_to_notion(filename, resp.content, "application/pdf")

        blocks = [{"type": "pdf", "pdf": {"type": "file_upload", "file_upload": {"id": upload_id}}}]
        if not children:
            blocks.append(
                {
                    "type": "heading_2",
                    "heading_2": {"rich_text": [{"type": "text", "text": {"content": "✍️ Mis notas"}}]},
                }
            )
        replaces = any(block["id"] == old_block_id for block in children)
        if replaces:
            position = {"type": "after_block", "after_block": {"id": old_block_id}}
        else:
            position = {"type": "start"}
        # `position` es de la versión nueva de la API, igual que los endpoints de markdown.
        added = notion_md.blocks.children.append(block_id=page_id, children=blocks, position=position)
        new_block = next(block for block in added["results"] if block["type"] == "pdf")
        save_pdf_version(page_id, version, new_block["id"])
        if replaces:
            notion.blocks.delete(block_id=old_block_id)
        return True
    except (APIResponseError, requests.RequestException) as error:
        warn(f"No se pudo copiar el PDF a {page_id}", error)
        return False


def save_pdf_version(page_id, version, block_id):
    value = {"rich_text": [{"text": {"content": f"{version}|{block_id}"}}]}
    notion.pages.update(page_id=page_id, properties={"PDF Canvas": value})


def build_canvas_link(html_url):
    # La Planner API a veces devuelve una ruta relativa (ej. "/courses/297/assignments/2447")
    # en vez de una URL absoluta. Sin el dominio, Notion no la reconoce como link clickeable.
    if not html_url:
        return None
    if html_url.startswith("http://") or html_url.startswith("https://"):
        return html_url
    return f"https://{CANVAS_DOMAIN}{html_url}"


def local_timezone():
    try:
        return ZoneInfo(TIMEZONE)
    except ZoneInfoNotFoundError:
        return timezone.utc


def date_mention(iso_datetime):
    # Fecha clickeable de Notion (se puede usar para recordatorios).
    tz = local_timezone()
    moment = datetime.fromisoformat(iso_datetime.replace("Z", "+00:00")).astimezone(tz)
    return (
        f'<mention-date start="{moment:%Y-%m-%d}" startTime="{moment:%H:%M}" '
        f'timeZone="{getattr(tz, "key", "UTC")}"/>'
    )


def format_number(value):
    return f"{value:g}" if isinstance(value, float) else str(value)


def submission_summary(submission):
    state = submission.get("workflow_state")
    if not state:
        return None
    text = SUBMISSION_STATE_LABELS.get(state, state)
    if submission.get("submitted_at"):
        text += f" el {date_mention(submission['submitted_at'])}"
    if submission.get("attempt"):
        text += f" (intento {submission['attempt']})"
    if submission.get("late"):
        text += " · **tarde**"
    if submission.get("missing"):
        text += " · **faltante**"
    return text


def rubric_markdown(rubric):
    rows = ["\t<tr>\n\t\t<td>Criterio</td>\n\t\t<td>Niveles</td>\n\t\t<td>Pts</td>\n\t</tr>"]
    for criterion in rubric:
        name = f"**{escape_text(criterion.get('description'))}**"
        if criterion.get("long_description"):
            name += f"<br>{escape_text(criterion['long_description'])}"
        levels = []
        for rating in criterion.get("ratings") or []:
            level = f"**{escape_text(rating.get('description'))}** ({format_number(rating.get('points'))})"
            if rating.get("long_description"):
                level += f": {escape_text(rating['long_description'])}"
            levels.append(level)
        rows.append(
            f"\t<tr>\n\t\t<td>{name}</td>\n\t\t<td>{'<br>'.join(levels)}</td>\n"
            f"\t\t<td>{format_number(criterion.get('points'))}</td>\n\t</tr>"
        )
    return '<table header-row="true">\n' + "\n".join(rows) + "\n</table>"


def details_markdown(description_html=None, facts=(), rubric=None, heading="Instrucciones"):
    base_url = f"https://{CANVAS_DOMAIN}"
    parts = []
    facts = [fact for fact in facts if fact]
    if facts:
        parts.append("\n".join(f"- {fact}" for fact in facts))
    description = html_to_notion_markdown(description_html, base_url)
    if description:
        parts.append(f"### {heading}\n{description}")
    if rubric:
        parts.append(f"### Rúbrica\n{rubric_markdown(rubric)}")
    return "\n\n".join(parts)


def assignment_facts(assignment):
    facts = []
    if assignment.get("points_possible") is not None:
        facts.append(f"**Puntos:** {format_number(assignment['points_possible'])}")
    types = [SUBMISSION_TYPE_LABELS.get(t, t) for t in assignment.get("submission_types") or []]
    if types:
        facts.append(f"**Tipo de entrega:** {', '.join(types)}")
    if assignment.get("allowed_extensions"):
        facts.append(f"**Formatos permitidos:** {escape_text(', '.join(assignment['allowed_extensions']))}")
    attempts = assignment.get("allowed_attempts")
    if attempts and attempts > 0:
        facts.append(f"**Intentos permitidos:** {attempts}")
    if assignment.get("unlock_at"):
        facts.append(f"**Disponible desde:** {date_mention(assignment['unlock_at'])}")
    if assignment.get("lock_at"):
        facts.append(f"**Cierra:** {date_mention(assignment['lock_at'])}")
    summary = submission_summary(assignment.get("submission") or {})
    if summary:
        facts.append(f"**Tu entrega:** {summary}")
    return facts


def planner_item_details(item, assignments):
    # Arma el contenido de la página para tareas, quizzes y discusiones.
    # Lo que tiene tarea asociada sale del índice ya descargado; quizzes y
    # discusiones sin calificar se piden aparte.
    ptype, pid = item["plannable_type"], item["plannable_id"]
    course_id = item.get("course_id")
    assignment = assignments.get((ptype, pid))
    facts = assignment_facts(assignment) if assignment else []
    description = assignment.get("description") if assignment else None
    rubric = assignment.get("rubric") if assignment else None

    if ptype == "quiz" and course_id:
        quiz = canvas_get_optional(f"https://{CANVAS_DOMAIN}/api/v1/courses/{course_id}/quizzes/{pid}")
        if quiz:
            if quiz.get("time_limit"):
                facts.append(f"**Tiempo límite:** {quiz['time_limit']} min")
            if quiz.get("question_count"):
                facts.append(f"**Preguntas:** {quiz['question_count']}")
            if not assignment and (quiz.get("allowed_attempts") or 0) > 0:
                facts.append(f"**Intentos permitidos:** {quiz['allowed_attempts']}")
            description = description or quiz.get("description")
    elif ptype == "discussion_topic" and not assignment and course_id:
        topic = canvas_get_optional(
            f"https://{CANVAS_DOMAIN}/api/v1/courses/{course_id}/discussion_topics/{pid}"
        )
        if topic:
            description = topic.get("message")

    if not (facts or description or rubric):
        return ""
    return details_markdown(description, facts, rubric)


def sync_page_details(page_id, details_md):
    # Escribe o actualiza la sección "Detalles de Canvas" del contenido de la
    # página sin tocar nada de lo que el estudiante escribió debajo. Devuelve
    # True si escribió algo.
    if not details_md:
        return False
    ref = hashlib.sha1(details_md.encode("utf-8")).hexdigest()[:10]
    section = f"{DETAILS_HEADING}\n{details_md}\n\n*{DETAILS_FOOTER} · ref:{ref}*\n---"
    path = f"pages/{page_id}/markdown"

    try:
        current = notion_md.request(path=path, method="GET")["markdown"]
        start = current.find(DETAILS_HEADING)
        if start == -1:
            # Página nueva o de antes de esta feature: se agrega arriba de todo.
            body = {
                "type": "insert_content",
                "insert_content": {
                    "content": f"{section}\n{NOTES_HEADING}\n",
                    "position": {"type": "start"},
                },
            }
        else:
            end = current.find(NOTES_HEADING, start)
            if end == -1:
                warn(f"No se encontró '{NOTES_HEADING}' en {page_id}; no se actualizan los detalles")
                return False
            old_section = current[start:end].rstrip("\n")
            match = DETAILS_REF.search(old_section)
            if match and match.group(1) == ref:
                return False  # sin cambios en Canvas
            body = {
                "type": "update_content",
                "update_content": {
                    "content_updates": [{"old_str": old_section, "new_str": section}]
                },
            }
        notion_md.request(path=path, method="PATCH", body=body)
        return True
    except APIResponseError as error:
        # Que una página con contenido raro no tumbe el sync completo.
        warn(f"No se pudieron escribir los detalles en {page_id}", error)
        return False


def set_canvas_complete(item, complete):
    # Refleja en Canvas lo que se marcó o desmarcó en Notion, usando el mismo
    # mecanismo que el checkbox de "marcar como hecho" en el To-Do de Canvas.
    # Nunca toca la entrega/calificación real, solo este flag del planner.
    # Devuelve False si Canvas no lo aceptó: se vuelve a intentar en la próxima corrida.
    override = item.get("planner_override") or {}
    payload = {
        "plannable_type": item["plannable_type"],
        "plannable_id": item["plannable_id"],
        "marked_complete": complete,
    }
    url = f"https://{CANVAS_DOMAIN}/api/v1/planner/overrides"
    try:
        if override.get("id"):
            resp = canvas.put(
                f"{url}/{override['id']}", headers=CANVAS_HEADERS, json=payload, timeout=CANVAS_TIMEOUT
            )
        else:
            resp = canvas.post(url, headers=CANVAS_HEADERS, json=payload, timeout=CANVAS_TIMEOUT)
        resp.raise_for_status()
        return True
    except requests.RequestException as error:
        warn("No se pudo actualizar el To-Do de Canvas", error)
        return False


def is_done_in_canvas(item, delivered):
    # Igual que el To-Do de Canvas: manda lo que marcó el estudiante y, si nunca
    # marcó nada, cuenta como hecho lo que ya entregó.
    override = item.get("planner_override") or {}
    if override.get("marked_complete") is not None:
        return bool(override["marked_complete"])
    return delivered


def merge_done(current, canvas_done, delivered):
    # Decide si el item queda hecho comparando con lo último que se sincronizó
    # ("Hecho en Canvas"): el lado que cambió desde entonces es el que manda.
    was_delivered = property_value(current.get("Entrega")) in DELIVERED_LABELS
    if delivered and not was_delivered:
        return True  # se acaba de entregar
    last_synced = bool(property_value(current.get("Hecho en Canvas")))
    notion_done = property_value(current.get("Status")) == "Done"
    return notion_done if notion_done != last_synced else canvas_done


def date_value(start):
    return {"date": {"start": start} if start else None}


def due_date(current, canvas_due):
    # Devuelve las propiedades de fecha a escribir y la fecha que queda en Notion.
    # Canvas manda cuando tiene fecha. Cuando no, se respeta la que se puso a mano;
    # solo se borra la que había venido de Canvas y el profesor quitó.
    properties = {"Fecha Canvas": date_value(canvas_due)}
    if canvas_due:
        properties["Due Date"] = date_value(canvas_due)
        return properties, canvas_due
    in_notion = ((current.get("Due Date") or {}).get("date") or {}).get("start")
    if in_notion and property_value(current["Due Date"]) == property_value(current.get("Fecha Canvas")):
        properties["Due Date"] = date_value(None)
        return properties, None
    return properties, in_notion


def due_moment(value):
    # Una fecha puesta a mano sin hora vence al final de ese día, hora local.
    if value and len(value) == 10:
        return datetime.fromisoformat(value).replace(hour=23, minute=59, tzinfo=local_timezone())
    return reports.parse_date(value)


def completed_at(current, item, submission, done, delivered):
    # Lo entregado usa la fecha de entrega. Lo marcado a mano, la fecha en que se
    # marcó. Lo calificado sin entrega en línea (papel) no tiene fecha conocida.
    if submission.get("submitted_at"):
        return submission["submitted_at"]
    if not done or delivered:
        return None
    previous = ((current.get("Completed At") or {}).get("date") or {}).get("start")
    override = item.get("planner_override") or {}
    marked = override.get("updated_at") if override.get("marked_complete") else None
    return previous or marked or datetime.now(timezone.utc).isoformat(timespec="seconds")


def upsert_item(data_source_id, item, assignments):
    # Devuelve los datos de la tarea para las alertas y los reportes.
    plannable = item.get("plannable") or {}
    canvas_id = f'{item["plannable_type"]}-{item["plannable_id"]}'

    properties = {
        "Name": {"title": [{"text": {"content": plannable.get("title", "Sin título")}}]},
        **type_properties(item["plannable_type"].replace("_", " ").title()),
        "Course": select_value(item.get("context_name") or "General"),
        "Canvas ID": {"rich_text": [{"text": {"content": canvas_id}}]},
        "Canvas Link": {"url": build_canvas_link(item.get("html_url"))},
    }

    # Tareas, quizzes y discusiones calificadas: la nota sale de la tarea asociada.
    assignment = assignments.get((item["plannable_type"], item["plannable_id"])) or {}
    submission = assignment.get("submission") or {}
    if submission.get("score") is not None:
        properties["Grade"] = {
            "rich_text": [
                {
                    "text": {
                        "content": format_grade(
                            submission["score"],
                            assignment.get("points_possible"),
                            submission.get("grade"),
                        )
                    }
                }
            ]
        }
        if assignment.get("points_possible"):
            percent = submission["score"] / assignment["points_possible"] * 100
            properties["Nota %"] = {"number": round(percent, 2)}

    label = submission_label(assignment) if assignment else None
    delivered = label in DELIVERED_LABELS
    if assignment:
        properties["Entrega"] = {"select": {"name": label}}
        if assignment.get("points_possible") is not None:
            properties["Puntos"] = {"number": assignment["points_possible"]}

    existing = find_existing_page(data_source_id, canvas_id)
    canvas_done = is_done_in_canvas(item, delivered)

    current = existing["properties"] if existing else {}
    due_properties, due = due_date(current, item.get("plannable_date"))
    properties.update(due_properties)
    done = merge_done(current, canvas_done, delivered)
    if done == canvas_done or set_canvas_complete(item, done):
        properties["Hecho en Canvas"] = {"checkbox": done}
        if done != (property_value(current.get("Status")) == "Done"):
            properties["Status"] = {"status": {"name": "Done" if done else "Not started"}}
    completed = completed_at(current, item, submission, done, delivered)
    properties["Created At"] = date_value(assignment.get("created_at"))
    properties["Completed At"] = date_value(completed)
    properties["Graded At"] = date_value(submission.get("graded_at") if label == "Calificado" else None)

    changed = False
    if existing:
        page = existing
        changed = update_page(existing, properties)
    else:
        page = notion.pages.create(
            parent={"type": "data_source_id", "data_source_id": data_source_id},
            properties=properties,
        )

    details_changed = sync_page_details(page["id"], planner_item_details(item, assignments))
    count_change(existing, changed, details_changed)
    return reports.Task(
        name=plannable.get("title") or "Sin título",
        course=item.get("context_name") or "General",
        done=done or delivered,
        label=label,
        due=due_moment(due),
        created=reports.parse_date(assignment.get("created_at")),
        completed=reports.parse_date(completed),
        graded=reports.parse_date(submission.get("graded_at")),
        score=submission.get("score"),
        points=assignment.get("points_possible"),
    )


def announcement_course(announcement):
    context_code = announcement.get("context_code", "")
    return int(context_code.split("_", 1)[1]) if context_code.startswith("course_") else None


def upsert_announcement(data_source_id, announcement, course_names):
    canvas_id = f'announcement-{announcement["id"]}'
    course_id = announcement_course(announcement)

    properties = {
        "Name": {"title": [{"text": {"content": announcement.get("title", "Sin título")}}]},
        **type_properties("Announcement"),
        "Course": select_value(course_names.get(course_id, "General")),
        "Canvas ID": {"rich_text": [{"text": {"content": canvas_id}}]},
        "Canvas Link": {"url": build_canvas_link(announcement.get("html_url"))},
    }
    if announcement.get("posted_at"):
        properties["Due Date"] = {"date": {"start": announcement["posted_at"]}}

    existing = find_existing_page(data_source_id, canvas_id)
    changed = False

    if existing:
        page = existing
        changed = update_page(existing, properties)
    else:
        page = notion.pages.create(
            parent={"type": "data_source_id", "data_source_id": data_source_id},
            properties=properties,
        )

    author = (announcement.get("author") or {}).get("display_name")
    facts = [f"**Publicado por:** {escape_text(author)}"] if author else []
    details_changed = sync_page_details(
        page["id"], details_markdown(announcement.get("message"), facts, heading="Mensaje")
    )
    count_change(existing, changed, details_changed)


def upsert_module_resource(data_source_id, course_id, module_name, item, course_names):
    canvas_id = f'module_item-{item["id"]}'
    link = item.get("html_url") or item.get("external_url")

    properties = {
        "Name": {"title": [{"text": {"content": item.get("title", "Sin título")}}]},
        **type_properties(MODULE_RESOURCE_TYPE_LABELS.get(item.get("type"), "Resource")),
        "Course": select_value(course_names.get(course_id, "General")),
        "Canvas ID": {"rich_text": [{"text": {"content": canvas_id}}]},
        "Canvas Link": {"url": build_canvas_link(link)},
        "Módulo": select_value(module_name),
    }

    existing = find_existing_page(data_source_id, canvas_id)
    changed = False
    content_changed = False

    if existing:
        page = existing
        changed = update_page(existing, properties)
    else:
        page = notion.pages.create(
            parent={"type": "data_source_id", "data_source_id": data_source_id},
            properties=properties,
        )

    # Las páginas de Canvas traen su contenido y los PDFs se copian enteros;
    # el resto de recursos (links, otros archivos) se quedan solo con el link.
    if item.get("type") == "Page" and item.get("url"):
        canvas_page = canvas_get_optional(item["url"])
        if canvas_page:
            content_changed = sync_page_details(
                page["id"], details_markdown(canvas_page.get("body"), heading="Contenido")
            )
    elif item.get("type") == "File" and item.get("url"):
        content_changed = sync_pdf(page, item)
    count_change(existing, changed, content_changed)


def upsert_course_grade(data_source_id, course_id, course_name, course_grades):
    grade = course_grades.get(course_id) or {}
    score = grade.get("current_score")
    letter = grade.get("current_grade")
    if score is None and letter is None:
        return  # curso sin notas cargadas todavía

    text = f"{score}%" if score is not None else ""
    if letter:
        text = f"{text} ({letter})" if text else letter

    canvas_id = f"course_grade-{course_id}"
    properties = {
        "Name": {"title": [{"text": {"content": f"Nota general: {course_name}"}}]},
        **type_properties("Course Grade"),
        "Course": select_value(course_name),
        "Canvas ID": {"rich_text": [{"text": {"content": canvas_id}}]},
        "Canvas Link": {"url": build_canvas_link(grade.get("html_url"))},
        "Grade": {"rich_text": [{"text": {"content": text}}]},
    }
    if score is not None:
        properties["Nota %"] = {"number": score}

    existing = find_existing_page(data_source_id, canvas_id)

    if existing:
        count_change(existing, update_page(existing, properties))
    else:
        notion.pages.create(
            parent={"type": "data_source_id", "data_source_id": data_source_id},
            properties=properties,
        )
        count_change(existing)


def alerts_source():
    return notion.databases.retrieve(database_id=ALERTS_DATABASE_ID)["data_sources"][0]["id"]


def alert_exists(title):
    same_title = {"property": "Alerta", "title": {"equals": title}}
    return bool(notion.data_sources.query(data_source_id=alerts_source(), filter=same_title)["results"])


def text_blocks(text):
    # Un párrafo por línea; Notion acepta hasta 100 bloques por llamada.
    return [
        {"type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": line[:MAX_TEXT]}}]}}
        for line in text.splitlines()
        if line.strip()
    ][:100]


NOTION_ERRORS = (HTTPResponseError, RequestTimeoutError, httpx.HTTPError)


def send_alert(kind, title, message, once=False, detail=""):
    # Crea una fila en la base de alertas; Notion la manda como notificación.
    # Best-effort: que falle un aviso no debe tumbar el sync. Con once=True no se
    # repite si ya hay una alerta con el mismo título. detail va dentro de la página.
    if not ALERTS_DATABASE_ID:
        return
    try:
        if once and alert_exists(title):
            return
        notion.pages.create(
            parent={"type": "data_source_id", "data_source_id": alerts_source()},
            properties={
                "Alerta": {"title": [{"text": {"content": title}}]},
                "Tipo": {"select": {"name": kind}},
                "Mensaje": {"rich_text": [{"text": {"content": shorten(message, MAX_TEXT)}}]},
                "Fecha": {"date": {"start": datetime.now(timezone.utc).isoformat(timespec="seconds")}},
            },
            children=text_blocks(detail),
        )
    except NOTION_ERRORS as error:
        warn("No se pudo enviar la alerta", error)


def write_with_qwen(prompt, facts):
    # Devuelve None si no hay llave o si Qwen falla: el reporte sale igual, sin redactar.
    if not OPENROUTER_API_KEY:
        return None
    try:
        return llm.chat(OPENROUTER_API_KEY, OPENROUTER_MODEL, prompt, f"DATOS\n\n{facts}")
    except RuntimeError as error:
        warn(f"Qwen no respondió ({error})")
        return None


def send_reports(tasks, announcements, course_grades, now):
    # Resumen diario desde las 8:00 y reporte semanal los domingos desde las 20:00,
    # una sola vez cada uno: el título lleva la fecha y se busca antes de llamar a Qwen.
    if not ALERTS_DATABASE_ID:
        return
    try:
        title = reports.daily_title(now)
        if title and not alert_exists(title):
            facts = reports.daily_facts(tasks, announcements, now)
            if facts:
                message = write_with_qwen(reports.DAILY_PROMPT, f"Hoy es {now:%d/%m/%Y}.\n\n{facts}")
                send_alert("Resumen diario", title, message or facts, detail=facts)

        period = reports.weekly_period(now)
        if period and not alert_exists(reports.weekly_title(*period)):
            facts = reports.weekly_facts(tasks, course_grades, *period)
            if facts:
                numbers, detail = facts
                comment = write_with_qwen(reports.WEEKLY_PROMPT, f"{numbers}\n\n{detail}")
                message = f"{numbers}\n\n{comment}" if comment else numbers
                send_alert("Reporte semanal", reports.weekly_title(*period), message, detail=detail)
    except NOTION_ERRORS as error:
        warn("No se pudieron revisar los reportes", error)


def remind_token_expiry():
    if not CANVAS_TOKEN_EXPIRES:
        return
    try:
        # GitHub Actions define GITHUB_REPOSITORY solo; falta únicamente al correr en local.
        repo = os.environ.get("GITHUB_REPOSITORY") or "TU_USUARIO/canvas-notion-sync"
        alert = token_expiry_alert(CANVAS_TOKEN_EXPIRES.strip(), datetime.now(local_timezone()).date(), repo)
    except ValueError as error:
        warn("CANVAS_TOKEN_EXPIRES no tiene el formato AAAA-MM-DD", error)
        return
    if alert:
        send_alert("Token", *alert, once=True)


def run():
    data_source_id = get_data_source_id()
    ensure_schema(data_source_id)
    remind_token_expiry()

    courses = fetch_active_courses()
    course_names = {course["id"]: course.get("name", "General") for course in courses}
    course_ids = list(course_names.keys())

    assignments = fetch_assignments(course_ids)
    course_grades = fetch_course_grades()

    items = fetch_planner_items()
    print(f"{len(items)} items encontrados en Canvas Planner")
    undated = fetch_undated_items(items, assignments, course_names)
    print(f"{len(undated)} tareas sin fecha de entrega")
    tasks = []
    missing_due = []
    for item in items + undated:
        task = upsert_item(data_source_id, item, assignments)
        if item["plannable_type"] in ("assignment", "quiz", "discussion_topic"):
            tasks.append(task)
        category = CATEGORIES.get(item["plannable_type"].replace("_", " ").title())
        if category == "Assignment" and not task.done and not task.due:
            missing_due.append((task.name, task.course))

    # Antes que anuncios y módulos: si algo de eso falla, la alerta ya salió.
    now = datetime.now(local_timezone())
    alert = due_soon_alert([(task.name, task.course, task.due) for task in tasks if not task.done], now)
    if alert:
        send_alert("Entregas", *alert)
    alert = missing_due_alert(missing_due, now)
    if alert:
        send_alert("Sin fecha", *alert, once=True, detail=alert[1])

    announcements = fetch_announcements(course_ids)
    print(f"{len(announcements)} anuncios encontrados en cursos activos")
    for announcement in announcements:
        upsert_announcement(data_source_id, announcement, course_names)
        announcement["course"] = course_names.get(announcement_course(announcement), "General")

    current_grades = [
        (name, course_grades[course_id]["current_score"])
        for course_id, name in course_names.items()
        if (course_grades.get(course_id) or {}).get("current_score") is not None
    ]
    send_reports(tasks, announcements, current_grades, now)

    resources = fetch_module_resources(course_ids)
    print(f"{len(resources)} recursos de módulos encontrados")
    for course_id, module_name, item in resources:
        upsert_module_resource(data_source_id, course_id, module_name, item, course_names)

    for course_id, course_name in course_names.items():
        upsert_course_grade(data_source_id, course_id, course_name, course_grades)


def summary():
    return (
        f"{stats['created']} nuevos · {stats['updated']} actualizados · "
        f"{stats['warnings']} avisos"
    )


def main():
    sync_status.report_start()
    try:
        run()
    except Exception as error:
        sync_status.report_finish(
            "Error",
            created=stats["created"],
            updated=stats["updated"],
            result=f"Falló: {error_label(error)}. Hasta ese punto: {summary()}.",
        )
        # Sin este aviso, no recibir alertas se confundiría con no tener entregas.
        hint = " Probablemente venció el token de Canvas." if "HTTPError 401" in error_label(error) else ""
        send_alert("Error", "Falló el sync de Canvas", f"{error_label(error)}.{hint}")
        raise

    if stats["warnings"]:
        state = "Completado con avisos"
    elif stats["created"] or stats["updated"]:
        state = "Éxito con cambios"
    else:
        state = "Éxito sin cambios"
    print(f"{state}: {summary()}")
    sync_status.report_finish(state, created=stats["created"], updated=stats["updated"], result=summary())


if __name__ == "__main__":
    main()
