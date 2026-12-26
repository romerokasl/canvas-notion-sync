# canvas-notion-sync

Sincroniza tareas, quizzes, discusiones, eventos, anuncios, recursos de módulos y notas de Canvas Instructure hacia una base de datos de Notion, corriendo cada 4 horas en GitHub Actions (disparado desde cron-job.org), y avisa de las entregas de hoy y mañana.

Guía completa: ver el post "Canvas + Notion: guía de sincronización" en Notion.

## Setup

1. **Fork / clona este repo.**
2. En GitHub, ve a **Settings → Secrets and variables → Actions** y agrega estos 4 secrets:
   - `CANVAS_DOMAIN` — ej. `tuescuela.instructure.com` (sin `https://`)
   - `CANVAS_TOKEN` — tu Canvas Access Token (Account → Settings → New Access Token)
   - `NOTION_TOKEN` — el Internal Integration Secret de tu integración de Notion
   - `NOTION_DATABASE_ID` — el ID de tu base de datos "Canvas Sync" en Notion
   - `ANNOUNCEMENTS_LOOKBACK_DAYS` (opcional) — cuántos días atrás de anuncios traer en cada corrida. Default: `30`.
   - `TIMEZONE` (opcional) — zona horaria para las fechas que aparecen dentro del contenido de cada página (ej. `America/El_Salvador`). Default en el workflow: `America/El_Salvador`. También define qué es "hoy" y "mañana" en las alertas.
3. Confirma que la base de datos de Notion tenga estas propiedades: `Name` (title), `Course` (select), `Type` (select), `Due Date` (date), `Status` (status), `Canvas Link` (url), `Canvas ID` (rich text), `Grade` (rich text).
   - `Type` va a ir recibiendo valores nuevos automáticamente (Notion los crea solo): `Assignment`, `Quiz`, `Discussion Topic`, `Calendar Event`, `Announcement`, `File`, `Page`, `External Url`, `External Tool`, `Course Grade`.
   - El resto de propiedades las crea el script si faltan. `Hecho en Canvas` y `PDF Canvas` son la memoria del sync: puedes ocultarlas, pero no las edites.
4. Confirma que tu integración de Notion esté conectada a esa base de datos (`···` → Connections).
   - La integración necesita las capabilities de contenido (leer, insertar y actualizar contenido), que vienen activas por defecto en una integración interna.
5. Ve a la pestaña **Actions** del repo y corre el workflow "Sync Canvas to Notion" manualmente (`Run workflow`) para probarlo.

   - En un fork, GitHub pide habilitar Actions primero en esa misma pestaña.

## Corrida automática cada 4 horas (cron-job.org)

El workflow no tiene `schedule`: GitHub descarta la mayoría de corridas programadas y deshabilita el workflow tras 60 días sin commits. En su lugar, [cron-job.org](https://cron-job.org) llama a la API de GitHub.

1. Crea un *fine-grained token* de GitHub solo para este repo, con **Actions: Read and write**.
2. En cron-job.org crea un cronjob:
   - **URL**: `https://api.github.com/repos/TU_USUARIO/canvas-notion-sync/actions/workflows/sync.yml/dispatches` (cambia `TU_USUARIO` por tu usuario de GitHub)
   - **Schedule**: `0 */4 * * *`, zona `America/El_Salvador` (0:00, 4:00, 8:00, 12:00, 16:00 y 20:00).
   - **Método**: `POST`, con body `{"ref":"master"}`.
   - **Headers**: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `Content-Type: application/json`, `X-GitHub-Api-Version: 2022-11-28`.
   - Activa el aviso por correo si falla.
3. Usa *Test run*: debe responder `204` y aparecer una corrida en **Actions**.

## Alertas de entregas

En cada corrida, si hay tareas, quizzes o discusiones sin entregar que vencen hoy o mañana, el script crea una fila en la base **Alertas Canvas** ([alerts.py](alerts.py)). El aviso se repite cada 4 horas hasta que la entregues o la marques `Done`. Además, una vez al día desde las 8:00, avisa de los assignments sin hacer que no tienen `Due Date`, hasta que la pongas. También avisa si el sync falla (por ejemplo, si venció el token de Canvas).

1. La base necesita `Alerta` (title), `Tipo` (select), `Mensaje` (text) y `Fecha` (date). Conéctale la integración del sync.
2. En GitHub, **Settings → Secrets and variables → Actions → Variables**, agrega `ALERTS_DATABASE_ID` con el ID de la base. Sin esta variable no se mandan alertas.
   - Agrega también `CANVAS_TOKEN_EXPIRES` con la fecha en que vence tu primer token de Canvas (`AAAA-MM-DD`). El aviso para renovarlo llega una semana antes y se repite solo cada 83 días: si renuevas con cada aviso por 90 días, siempre llega una semana antes de vencer. No hay que cambiar la fecha. El aviso trae los datos para copiar en Canvas, incluida la nueva fecha de vencimiento.
3. En Notion, agrega a la base una automatización: *página añadida → enviar notificación* a ti. Es lo que la manda al teléfono.

## Resumen diario y reporte semanal (Qwen)

Llegan por la misma base **Alertas Canvas**, dentro de las corridas normales ([reports.py](reports.py)). Python calcula los datos y Qwen, vía OpenRouter ([llm.py](llm.py)), los redacta. Si Qwen falla o no hay llave, llegan los mismos datos sin redactar.

- **Resumen diario**, en la primera corrida desde las 8:00: qué vencía ayer y si lo hiciste, qué completaste, notas nuevas, atrasadas, próximos 7 días y anuncios recientes que todavía sirvan. Si no hay nada que contar, no llega.
- **Reporte semanal**, los domingos a las 20:00: completadas (y comparación con la semana anterior), tardías, vencidas sin hacer, notas y promedio, días de creada a completada, anticipación con la que entregas, lo que viene y un comentario con sugerencias. El detalle por tarea queda dentro de la página.

Setup: agrega el secret `OPENROUTER_API_KEY`. Opcional: la variable `OPENROUTER_MODEL` (default `qwen/qwen3.7-flash`).

Privacidad: con la llave puesta, los nombres de tareas y cursos, tus notas y el texto de los anuncios recientes se envían a OpenRouter.

Las fechas quedan en `Created At` (cuando el profesor creó la tarea en Canvas), `Completed At` (cuando la entregaste o la marcaste como hecha), `Graded At` y la fórmula `Days to Complete`. Lo calificado sin entrega en línea no tiene `Completed At`.

## Botón "Sincronizar ahora" en Notion (opcional)

Para forzar un sync sin esperar las 4 horas. Notion no puede llamar la API de GitHub directamente, así que el botón manda un webhook a un relay en Vercel ([api/trigger.py](api/trigger.py)) que valida un secreto y dispara el workflow con `workflow_dispatch`.

```
Botón de Notion ──POST + X-Trigger-Secret──▶ Vercel /api/trigger ──workflow_dispatch──▶ GitHub Actions ──▶ sync.py
```

### Setup

1. **Token de GitHub**: crea un *fine-grained token* (Settings → Developer settings → Fine-grained tokens) solo para este repo, con el permiso **Actions: Read and write**. Ponle fecha de expiración.
2. **Secreto del botón**: genera uno con `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
3. **Vercel**: importa el repo como proyecto con *Framework Preset* = **Other** (si queda en "Python" el build falla con `PYTHON_ENTRYPOINT_NOT_FOUND`). Agrega en Settings → Environment Variables, solo para **Production** y como *Sensitive*:
   - `GITHUB_TOKEN` — el token del paso 1
   - `TRIGGER_SECRET` — el secreto del paso 2
   - `GITHUB_REPO` — tu repo, `TU_USUARIO/canvas-notion-sync`
   - `GITHUB_REF` (opcional) — rama a correr. Default: `master`.

   Después de cambiar variables hay que redesplegar (`vercel deploy --prod --yes` o *Redeploy* en el dashboard). [.vercelignore](.vercelignore) hace que solo se publique `api/`.
4. **Notion**: agrega un bloque `/button` (ej. "🔄 Sincronizar ahora") con la acción **Send webhook**:
   - URL: `https://<tu-proyecto>.vercel.app/api/trigger`
   - Custom header: `X-Trigger-Secret` = el secreto del paso 2

### Uso y verificación

Al pulsar el botón el sync queda en cola en GitHub Actions y Notion se actualiza en ~2–3 min. Notion no muestra si el webhook funcionó; para confirmarlo:

- En **Actions** debe aparecer una corrida nueva a la hora en que lo pulsaste, o desde la terminal: `gh run list --workflow sync.yml --limit 3`.
- Si no aparece, revisa los logs del proyecto en Vercel (`POST /api/trigger`): `401` = el header no coincide con `TRIGGER_SECRET`; `429` = llegaste al límite diario o al tiempo mínimo entre syncs (ver [Límites](#límites)); `403` = lo bloqueó el Firewall; `500` = falta `GITHUB_REPO`; `502` = falla el token de GitHub (permisos o expiró).
- Prueba manual (en PowerShell usa `curl.exe`, no `curl`):
  ```bash
  curl.exe -X POST https://<tu-proyecto>.vercel.app/api/trigger -H "X-Trigger-Secret: <secreto>"
  ```

### Límites

cron-job.org corre 6 veces al día (cada 4 h) y esas corridas cuentan para el límite, así que quedan unas 8 para el botón.

| Límite | Default | Respuesta | Variable en Vercel |
|---|---|---|---|
| Syncs en las últimas 24 h (cron-job.org + manuales) | 14 | `429` | `TRIGGER_DAILY_LIMIT` |
| Tiempo mínimo entre el último sync y el botón | 10 min | `429` | `TRIGGER_COOLDOWN_MINUTES` |

El contador es el propio historial de GitHub Actions (corridas `workflow_dispatch`), así que no hace falta base de datos; las corridas lanzadas a mano desde GitHub y las de cron-job.org también cuentan. El límite solo frena al botón, nunca a cron-job.org. Si GitHub no responde, el relay no dispara (falla cerrado). Además el workflow tiene `concurrency`: como máximo una corrida activa y una en espera.

### Seguridad

Capas, de afuera hacia adentro:

1. **Vercel Firewall** (Settings → Firewall del proyecto), antes de que se ejecute la función:
   - *Trigger: solo POST con header* — `403` a todo lo que llegue a `/api/trigger` sin ser `POST` o sin el header `X-Trigger-Secret`.
   - *Trigger: rate limit por IP* — más de 10 llamadas por hora desde una IP reciben `403` durante el resto de esa hora.
2. **Secreto** — sin el valor exacto de `TRIGGER_SECRET` responde `401` (comparación en tiempo constante). El body del webhook se ignora.
3. **Cuota** — aun con el secreto, máximo `TRIGGER_DAILY_LIMIT` syncs por 24 h (ver arriba), así que un secreto filtrado no sirve para abusar de Canvas/Notion.
4. **Alcance del token** — el PAT solo tiene Actions sobre este repo, y el relay solo puede disparar `sync.yml` en `GITHUB_REF`. Las variables son *Sensitive* y solo existen en Production; los previews (incluidos PRs de forks) no las reciben y piden login de Vercel.

Cualquiera con permiso de edición sobre la página del botón puede ver el header, así que mantén esa página privada. Si el secreto se filtra, genera otro, cámbialo en Vercel y en el botón, y redespliega.

## Estado del sync en Notion (opcional)

Cada corrida (cron o botón) escribe su resultado en una fila `Canvas → Notion` de una base aparte, **Estado de sincronización** ([sync_status.py](sync_status.py)), separada de `Canvas Sync`. Así sabes cuándo terminó el sync que lanzaste con el botón y si encontró cambios.

| Propiedad | Tipo | Qué guarda |
|---|---|---|
| `Proceso` | title | `Canvas → Notion` (la fila se crea sola si no existe) |
| `Estado` | select | `En ejecución`, `Éxito con cambios`, `Éxito sin cambios`, `Completado con avisos`, `Error` |
| `Último intento` / `Última finalización` | date | inicio y fin de la corrida |
| `Nuevos` / `Actualizados` | number | páginas creadas / con propiedades o contenido cambiado |
| `Resultado` | text | resumen: nuevos · actualizados · avisos (o el tipo de error) |
| `Corrida GitHub` | url | link a la corrida de Actions |

Setup:

1. Crea la base con esas propiedades y conecta a ella la misma integración de Notion del sync (`···` → Connections).
2. En GitHub, **Settings → Secrets and variables → Actions → Variables**, agrega `SYNC_STATUS_DATABASE_ID` con el ID de la base (es un ID, no un secreto). Sin esta variable el reporte simplemente no corre.

El reporte es best-effort: si Notion falla o la integración no tiene acceso, el sync sigue igual y el log muestra un aviso. `sync.py` reporta su propio final (incluido `Error` si se cae); si el job falla antes (ej. `pip install`) o se cancela, el último paso del workflow marca `Error`.

## Logs públicos

El repo es público, así que sus logs de Actions también. El script imprime solo conteos (items encontrados, nuevos, actualizados, avisos) y nunca nombres de cursos, tareas o archivos. Los errores se registran solo con su tipo y código HTTP, porque el texto de algunos errores de Canvas incluye URLs de descarga con tokens.

## Correr localmente (opcional)

```bash
pip install -r requirements.txt
export CANVAS_DOMAIN="tuescuela.instructure.com"
export CANVAS_TOKEN="..."
export NOTION_TOKEN="..."
export NOTION_DATABASE_ID="..."
python sync.py
```

Pruebas (sin red ni tokens): `pip install pytest && python -m pytest tests`.

## Cómo funciona

- Llama a `GET /api/v1/planner/items` de Canvas, que agrupa tareas, quizzes, discusiones con fecha y eventos de calendario en una sola respuesta paginada. Las tareas sin fecha de entrega, que el planner no devuelve, se agregan aparte.
- Si cambia la fecha de entrega en Canvas, cambia en Notion en la siguiente corrida; si el profesor la quita, se borra. Si Canvas no trae fecha, se respeta la que pongas a mano en `Due Date`; `Fecha Canvas` es la memoria del sync para distinguir ambos casos (puedes ocultarla, no editarla).
- Las llamadas a Canvas tienen timeout y se reintentan hasta 4 veces ante fallos de red o errores temporales.
- Por cada item, hace upsert en Notion usando `Canvas ID` (`plannable_type-plannable_id`) como llave para evitar duplicados en corridas repetidas.
- También trae los cursos activos y sus anuncios (`GET /api/v1/announcements`, últimos `ANNOUNCEMENTS_LOOKBACK_DAYS` días) y los sincroniza como items con `Type = Announcement`.
- Recorre los módulos de cada curso (`GET /api/v1/courses/:id/modules` + `.../items`) y sincroniza los recursos de contenido (archivos, páginas, enlaces/herramientas externas) con `Type = File/Page/External Url/External Tool` y el nombre del módulo en `Módulo`. Los items de módulo que son en realidad tareas/quizzes/discusiones se ignoran acá porque ya llegan por el planner.
- Trae las notas: por actividad (`GET /api/v1/courses/:id/assignments?include[]=submission`, propia entrega del estudiante) se guardan en la propiedad `Grade` del item de esa tarea; y la nota general por materia (`GET /api/v1/users/self/enrollments`) se sincroniza como una fila aparte por curso con `Type = Course Grade`, que se actualiza en el lugar en cada corrida.
- Escribe el contenido de cada página en una sección **📌 Detalles de Canvas** al inicio, para no tener que abrir Canvas:
  - Tareas, quizzes y discusiones: puntos, tipo de entrega, formatos permitidos, intentos, fechas de apertura/cierre, estado de tu entrega, instrucciones completas y rúbrica (como tabla).
  - Anuncios: el mensaje completo. Páginas de módulos: el contenido de la página.
  - El HTML de Canvas se convierte a markdown de Notion ([notion_markdown.py](notion_markdown.py)) y se escribe con `PATCH /v1/pages/:id/markdown` (API `2026-03-11`). Las ecuaciones del editor de Canvas quedan como ecuaciones de Notion; las imágenes quedan como link porque requieren sesión de Canvas.
  - Debajo queda un encabezado **✍️ Mis notas**: todo lo que escribas ahí no se toca. La sección de Canvas se reemplaza solo cuando cambia algo en Canvas (lleva un `ref:` con un hash en su pie), así que no edites dentro de ella.
- Propiedades extra para priorizar (se crean solas si faltan): `Puntos`, `Entrega` (Sin entregar / Entregado / Tarde / Calificado / Faltante / No aplica), `Nota %`, y las fórmulas `Días restantes` y `Urgencia` (⚫ Vencida / 🔴 Alta ≤48 h / 🟠 Media ≤7 días / 🟢 Baja). Si Canvas dice que ya entregaste, el item pasa a `Done`. Cuando te califican, `Entrega` pasa a `Calificado`, también si entregaste tarde o si no había entrega en línea.
- Los PDFs de los módulos se copian dentro de su página de Notion (File Upload API) y se reemplazan si el profesor los actualiza. Otros PDFs que agregues tú no se tocan.
- Solo se escriben las propiedades que cambiaron, para no marcar todas las páginas como editadas en cada corrida.
- Nada se archiva ni se borra: las tareas viejas quedan como historial. Para no verlas, filtra la vista o el gráfico por `Due Date` (por ejemplo, último mes en adelante).
- `Category` agrupa los tipos para filtrar y graficar: `Assignment` (tareas y discusiones), `Quiz`, `Module` (archivos, páginas y enlaces) y `Announcement`. Los eventos y la nota general del curso quedan sin categoría.
- `Revisado Mod` y `Revisado Ann` son casillas para que marques los recursos de módulos y los anuncios que ya viste. Lo nuevo llega desmarcado y el sync nunca las cambia. Para ver lo pendiente, filtra por `Category = Module` y `Revisado Mod` desmarcado, o por `Category = Announcement` y `Revisado Ann` desmarcado.
- Sync bidireccional parcial, limitado al flag de "completado" (nunca toca entregas ni calificaciones). `Hecho en Canvas` guarda el último estado sincronizado; el lado que cambió desde entonces es el que manda:
  - Canvas → Notion: si marcas o desmarcas el item en el To-Do de Canvas, `Status` pasa a `Done` o a `Not started`.
  - Notion → Canvas: si pones `Status = Done` o se lo quitas, se marca o desmarca en el To-Do de Canvas (`POST/PUT /api/v1/planner/overrides`).
  - Fuera de ese flag, el resto de los campos siguen siendo de un solo sentido: Canvas → Notion. Las notas son de solo lectura (Canvas → Notion), nunca se escriben calificaciones de vuelta.

## UPGRADES

Este fork parte del repo original de [SantiMerino](https://github.com/SantiMerino/canvas-notion-sync), que ya sincronizaba tareas, anuncios, módulos, notas, rúbricas y PDFs, y ya tenía el botón de Notion y el estado del sync. Esto es lo que cambia respecto a esa versión.

### Agregado

- **Alertas al teléfono** ([alerts.py](alerts.py)): lo que vence hoy o mañana (se repite en cada corrida hasta que se haga), fallos del sync y un aviso una semana antes de que venza el token de Canvas, con los datos para renovarlo.
- **Resumen diario y reporte semanal** ([reports.py](reports.py), [llm.py](llm.py)): Python calcula los datos y Qwen los redacta.
- **Desmarcar también se sincroniza**: antes solo viajaba el "hecho"; ahora marcar y desmarcar funciona en ambos sentidos.
- **Tareas sin fecha de entrega**, que el planner de Canvas no devuelve.
- **Columnas nuevas**: `Category`, `Módulo`, `Revisado Mod`, `Revisado Ann`, `Created At`, `Completed At`, `Graded At`, `Days to Complete`, y dos internas del sync (`Hecho en Canvas`, `PDF Canvas`).
- **Reintentos y timeout** en las llamadas a Canvas, y más reintentos cuando Notion limita la velocidad.
- **Pruebas** ([tests/test_sync.py](tests/test_sync.py)) con Canvas y Notion simulados, sin red ni tokens.

### Cambiado

- **Quién dispara el sync**: cron-job.org cada 4 horas, en vez del `schedule` de GitHub cada 3. GitHub se saltaba la mayoría de corridas y deshabilita los workflows programados tras 60 días sin commits.
- **PDFs**: se vuelven a copiar si el profesor los actualiza; antes se copiaban una sola vez.
- **`Calificado`**: también cubre lo entregado tarde y lo calificado sin entrega en línea.
- **Fecha de entrega**: si el profesor la quita en Canvas, también se borra en Notion.
- **Límite diario del botón**: de 8 a 14, porque las corridas de cron-job.org cuentan.
- **Zona horaria por defecto** en el workflow: `America/El_Salvador`, en vez de UTC.

### Eliminado

- **El archivado automático** y su variable `ARCHIVE_OVERDUE_AFTER_DAYS`: las tareas viejas se quedan como historial para hacer gráficos. De paso se corrige que un anuncio marcado `Done` se archivara y se volviera a crear en cada corrida.
- **Las columnas para Notion AI** (`Resumen`, `Esfuerzo (h)`, `Revisar con IA`): el script ya no las crea.
- **El `schedule` de GitHub Actions.**

### Servicios de terceros

| Servicio | Para qué | ¿Nuevo? | Costo |
|---|---|---|---|
| [cron-job.org](https://cron-job.org) | Disparar el sync cada 4 horas | Sí | Gratis |
| [OpenRouter](https://openrouter.ai) con `qwen/qwen3.7-flash` | Redactar los reportes (opcional) | Sí | Menos de 1 centavo de dólar al mes, estimado |
| Automatizaciones de Notion | Mandar las alertas al teléfono | Sí | Según el plan de Notion |
| GitHub Actions | Correr el sync | No | Gratis en repos públicos |
| Vercel | Botón "Sincronizar ahora" (opcional) | No | — |

Con OpenRouter activado, los nombres de tareas y cursos, las notas y el texto de los anuncios recientes salen hacia ese servicio. Sin la llave, los reportes llegan igual, sin redactar y sin enviar nada.

### Antes de usarlo en otra cuenta o hacer merge

- **El botón ahora exige `GITHUB_REPO`** en Vercel; antes apuntaba por defecto al repo original. Si ya usas el botón, agrega la variable y redespliega.
- **Sin cron-job.org no hay corridas automáticas**: configúralo antes de quitar el `schedule`.
- **Si ya tenías una base con tareas archivadas**: como ya no se archiva, las que Canvas siga devolviendo se volverán a crear.
- **Secrets y variables nuevos**, todos opcionales: `OPENROUTER_API_KEY` (secret), `ALERTS_DATABASE_ID`, `CANVAS_TOKEN_EXPIRES` y `OPENROUTER_MODEL` (variables).
- **Cada estudiante necesita su propia copia**: el sync usa un solo token de Canvas y una sola base de Notion.
- **Aún sin probar con cuentas reales**: la redacción de Qwen y el marcado y desmarcado entre Notion y Canvas. Sí pasaron las pruebas simuladas.
