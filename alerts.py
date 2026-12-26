"""Alertas de entregas próximas, fechas faltantes y el token de Canvas. Funciones puras: reciben los datos y arman el aviso.

sync.py escribe el aviso como una fila nueva en la base "Alertas Canvas" de
Notion, y una automatización de Notion ("página añadida → enviar notificación")
lo manda al teléfono. Mismo mecanismo que financesbot.
"""

from datetime import date, timedelta

# Notion rechaza textos de más de 2000 caracteres.
MAX_TEXT = 1900
MAX_TITLE = 200

# Hora local desde la que sale el aviso diario de fechas faltantes, para que no
# llegue de madrugada.
MISSING_DUE_HOUR = 8

# Canvas da tokens de 90 días como máximo y se avisa 7 días antes. Si se renueva con
# cada aviso, el siguiente toca 83 días después, otra vez una semana antes de vencer.
TOKEN_DAYS = 90
TOKEN_NOTICE_DAYS = 7
TOKEN_REMINDER_EVERY = TOKEN_DAYS - TOKEN_NOTICE_DAYS


def shorten(text, limit):
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def due_soon_alert(tasks, now):
    """Aviso con las tareas pendientes que vencen hoy o mañana, o None si no hay.

    tasks: lista de (nombre, curso, fecha de entrega) aún sin entregar.
    now: hora actual en la zona del estudiante; define qué es "hoy".
    """
    today = now.date()
    days = {today: "Hoy", today + timedelta(days=1): "Mañana"}
    due_soon = []
    for name, course, due in tasks:
        if not due:
            continue
        due = due.astimezone(now.tzinfo)
        if due.date() in days:
            due_soon.append((due, name, course))
    if not due_soon:
        return None

    due_soon.sort()
    names = {}
    for due, name, _ in due_soon:
        names.setdefault(days[due.date()], []).append(name)
    title = " · ".join(f"{day}: {', '.join(group)}" for day, group in names.items())
    lines = [f"{days[due.date()]} {due:%H:%M} · {course} · {name}" for due, name, course in due_soon]
    return shorten(title, MAX_TITLE), shorten("\n".join(lines), MAX_TEXT)


def missing_due_alert(tasks, now):
    """Aviso para ponerle fecha a las tareas que no la tienen, o None si no toca.

    tasks: lista de (nombre, curso) de assignments sin hacer y sin fecha.
    El título solo lleva el día, así con once=True sale una vez al día.
    """
    if not tasks or now.hour < MISSING_DUE_HOUR:
        return None
    title = f"Agrega la fecha de entrega · {now:%d/%m/%Y}"
    lines = [f"{course} · {name}" for name, course in tasks]
    return title, shorten("\n".join(lines), MAX_TEXT)


def token_expiry_alert(first_expiry, today, repo):
    """Aviso para renovar el token de Canvas, o None si aún no toca el primero.

    first_expiry: fecha AAAA-MM-DD en que vence el primer token. El primer aviso es
    una semana antes y se repite cada TOKEN_REMINDER_EVERY días, sin cambiar la
    fecha. El título es el mismo durante todo un ciclo, para avisar una sola vez.
    repo: "usuario/repo" donde se guarda el secret.
    """
    first = date.fromisoformat(first_expiry) - timedelta(days=TOKEN_NOTICE_DAYS)
    if today < first:
        return None
    cycles = (today - first).days // TOKEN_REMINDER_EVERY
    reminder_day = first + timedelta(days=cycles * TOKEN_REMINDER_EVERY)
    deadline = reminder_day + timedelta(days=TOKEN_NOTICE_DAYS)
    # Fecha para copiar tal cual en Canvas, con el mes en inglés como en su formulario.
    new_expiry = reminder_day + timedelta(days=TOKEN_DAYS)
    new_expiry = f"{new_expiry:%B} {new_expiry.day}, {new_expiry.year}"
    return (
        f"Renueva el token de Canvas · Expiration date: {new_expiry}",
        f"El token actual vence el {deadline:%d/%m/%Y}. En Canvas: Account → Settings → New Access Token.\n"
        "Purpose: canvas-notion-sync\n"
        f"Expiration date: {new_expiry}\n"
        "Expiration time: 12:00 PM\n"
        "Luego corre esto y pega el token nuevo:\n"
        f"gh secret set CANVAS_TOKEN -R {repo}",
    )
